"""Live progress tracking and Ansible rolling-upgrade log parsing for Agent Factory."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .artifacts import FACTORY_DIR_NAME, factory_dir, read_json, write_json

PROGRESS_FILE_NAME = "progress.json"
DEFAULT_HEARTBEAT_TTL_SECONDS = 360.0

_PLAY_RE = re.compile(r"^PLAY\s+\[(?P<name>.+?)\](?:\s+.*)?$")
_TASK_RE = re.compile(r"^TASK\s+\[(?P<name>.+?)\](?:\s+.*)?$")
_HOST_RESULT_RE = re.compile(
    r"^(?P<status>ok|changed|skipping|fatal|failed|unreachable):\s+\[(?P<target>[^\]]+)\]",
    re.IGNORECASE,
)
_RECAP_HEADER_RE = re.compile(r"^PLAY\s+RECAP\b")
_RECAP_LINE_RE = re.compile(
    r"^(?P<host>\S+)\s*:\s*ok=(?P<ok>\d+)\s+changed=(?P<changed>\d+)\s+"
    r"unreachable=(?P<unreachable>\d+)\s+failed=(?P<failed>\d+)"
)
_SOAK_RE = re.compile(r"(SOAK_(?:OK|FAIL|BREACH)[^'\"\r\n]*)")
_SETTLE_RE = re.compile(r"(IO_SETTLE_(?:OK|FAIL|BREACH)[^'\"\r\n]*)")
_TASK_HOST_HINT_RE = re.compile(r"^(?:Soak|Settle)\s+[—-]\s+(?P<host>\S+)\s+must\b", re.IGNORECASE)
_SOAK_HOST_HINT_RE = re.compile(r"SOAK_(?:OK|FAIL|BREACH):\s+(?P<host>\S+)\b")
_PKGS_CHANGED_RE = re.compile(r"Packages changed:\s*(\d+)")


def _fmt_age(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    mins, rem_s = divmod(total, 60)
    if mins < 60:
        return f"{mins}m{rem_s:02d}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m:02d}m"


def _classify_ansible_phase(task_name: str) -> str:
    low = task_name.lower()
    if "gather" in low and "fact" in low:
        return "facts"
    if "pre-flight" in low or "preflight" in low:
        return "preflight"
    if "uncordon" in low:
        return "uncordon"
    if "cordon" in low:
        return "cordon"
    if "drain" in low:
        return "drain"
    if "settle" in low:
        return "io_settle"
    if "soak" in low:
        return "soak"
    if "reboot node" in low or low.startswith("reboot "):
        return "reboot"
    if "wait for" in low or "ensure kubelet" in low or "ensure keepalived" in low or "reachable post-upgrade" in low:
        return "wait_ready"
    if "upgrade_deb" in low or "apt" in low or "debian package upgrade" in low:
        return "apt"
    if "display" in low and "status" in low:
        return "verify"
    if "check if reboot" in low or "decide whether this host will reboot" in low:
        return "reboot_check"
    return "task"


def _clean_host_token(raw: str) -> str:
    token = raw.strip()
    if "->" in token:
        token = token.split("->", 1)[0].strip()
    if " " in token:
        token = token.split()[0].strip()
    return token


def _is_protected_play(play_name: str) -> bool:
    low = play_name.lower()
    return (
        "standalone mesh peers" in low
        or "production" in low
        or "no reboot" in low
        or "reboot disabled" in low
    )


def _short_wave_label(play_name: str) -> str:
    text = play_name.strip()
    for prefix in ("Rolling OS upgrade — ", "Rolling OS upgrade - "):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.strip()


@dataclass(frozen=True)
class ProgressSnapshot:
    """Normalized live progress state for a Factory lane."""

    source: str
    kind: str
    updated_at: float
    heartbeat_ttl_s: float = DEFAULT_HEARTBEAT_TTL_SECONDS
    phase: str = ""
    current_wave: str = ""
    current_target: str = ""
    completed: int = 0
    total: int | None = None
    failed: int = 0
    detail: str = ""
    log_path: str | None = None
    items: tuple[dict[str, Any], ...] = ()
    status: str = "running"

    @property
    def is_done(self) -> bool:
        return self.status.lower() in ("done", "completed", "succeeded") or self.phase.lower() == "done"

    @property
    def is_failed(self) -> bool:
        return self.status.lower() in ("failed", "error") or self.failed > 0

    def age_seconds(self, now: float | None = None) -> float:
        ref = time.time() if now is None else now
        return max(0.0, ref - self.updated_at)

    def is_stalled(self, now: float | None = None) -> bool:
        if self.is_done or self.status.lower() in ("failed", "error"):
            return False
        if self.heartbeat_ttl_s <= 0:
            return False
        return self.age_seconds(now=now) > self.heartbeat_ttl_s

    def count_label(self) -> str:
        if self.total is not None and self.total > 0:
            return f"{self.completed}/{self.total}"
        return f"{self.completed}✓"

    def compact_summary(self, max_width: int = 36, *, now: float | None = None) -> str:
        parts: list[str] = []
        if self.is_stalled(now=now):
            parts.append(f"STALL({_fmt_age(self.age_seconds(now=now))})")
        elif self.is_failed:
            parts.append(f"FAIL({self.failed})")
        elif self.is_done:
            parts.append("DONE")
        if self.total is not None or self.completed > 0:
            parts.append(self.count_label())
        if self.current_target and not self.is_done:
            target_part = f"{self.current_target}:{self.phase}" if self.phase else self.current_target
            parts.append(target_part)
        elif self.phase and not self.is_done:
            parts.append(self.phase)
        elif self.detail:
            parts.append(self.detail)
        text = " ".join(p for p in parts if p).strip() or self.detail or self.phase or self.status
        if len(text) <= max_width:
            return text
        if max_width <= 3:
            return text[:max_width]
        return text[: max_width - 3] + "..."

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        ref = time.time() if now is None else now
        return {
            "source": self.source,
            "kind": self.kind,
            "status": self.status,
            "updated_at": self.updated_at,
            "age_seconds": round(self.age_seconds(now=ref), 1),
            "heartbeat_ttl_s": self.heartbeat_ttl_s,
            "stalled": self.is_stalled(now=ref),
            "phase": self.phase,
            "current_wave": self.current_wave,
            "current_target": self.current_target,
            "completed": self.completed,
            "total": self.total,
            "failed": self.failed,
            "detail": self.detail,
            "log_path": self.log_path,
            "items": [dict(item) for item in self.items],
        }


def _coerce_float(val: Any, default: float) -> float:
    try:
        out = float(val)
        return out if out >= 0 else default
    except (TypeError, ValueError):
        return default


def _coerce_int(val: Any, default: int | None) -> int | None:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def read_progress(worktree: str | Path) -> ProgressSnapshot | None:
    """Read and normalize <worktree>/.factory/progress.json if present."""
    path = Path(worktree) / FACTORY_DIR_NAME / PROGRESS_FILE_NAME
    if not path.is_file():
        return None
    raw = read_json(path)
    if not isinstance(raw, dict):
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = time.time()
    updated_at = _coerce_float(raw.get("updated_at"), mtime)
    ttl = _coerce_float(raw.get("heartbeat_ttl_s"), DEFAULT_HEARTBEAT_TTL_SECONDS)
    raw_items = raw.get("items")
    items: tuple[dict[str, Any], ...] = tuple(
        dict(it) for it in raw_items if isinstance(it, Mapping)
    ) if isinstance(raw_items, list) else ()
    completed = _coerce_int(raw.get("completed"), 0) or 0
    total = _coerce_int(raw.get("total"), None)
    failed = _coerce_int(raw.get("failed"), 0) or 0
    phase = str(raw.get("phase") or "").strip()
    status = str(raw.get("status") or ("failed" if failed > 0 else ("done" if phase == "done" else "running"))).strip()
    return ProgressSnapshot(
        source="progress_json",
        kind=str(raw.get("kind") or "generic"),
        updated_at=updated_at,
        heartbeat_ttl_s=ttl,
        phase=phase,
        current_wave=str(raw.get("current_wave") or "").strip(),
        current_target=str(raw.get("current_target") or "").strip(),
        completed=max(0, completed),
        total=total if (total is None or total >= 0) else None,
        failed=max(0, failed),
        detail=str(raw.get("detail") or "").strip(),
        log_path=str(raw.get("log_path") or "").strip() or None,
        items=items,
        status=status or "running",
    )


def write_progress(worktree: str | Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write <worktree>/.factory/progress.json."""
    fdir = factory_dir(worktree)
    doc = dict(payload)
    doc.setdefault("updated_at", time.time())
    doc.setdefault("heartbeat_ttl_s", DEFAULT_HEARTBEAT_TTL_SECONDS)
    path = fdir / PROGRESS_FILE_NAME
    write_json(path, doc)
    return path


def parse_ansible_rolling_log(
    log_path: str | Path,
    *,
    total_hosts: int | None = None,
    heartbeat_ttl_s: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
) -> ProgressSnapshot | None:
    """Parse an Ansible rolling-upgrade stdout log into a ProgressSnapshot."""
    path = Path(log_path)
    if not path.is_file():
        return None
    try:
        st = path.stat()
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.strip():
        return None

    lines = text.splitlines()
    play_idx = 0
    current_wave = ""
    current_task = ""
    current_phase = ""
    active_key = ""
    in_recap = False
    recap_seen = False

    slot_order: list[str] = []
    slots: dict[str, dict[str, Any]] = {}

    def _is_redacted(token: str) -> bool:
        return not token or "$REDACTED$" in token

    def _slot_key(host: str) -> tuple[str, str]:
        if _is_redacted(host):
            return (f"play-{play_idx}", f"wave#{play_idx}")
        return (host, host)

    def _ensure_slot(host: str) -> tuple[str, dict[str, Any]]:
        key, label = _slot_key(host)
        if key not in slots:
            slot_order.append(key)
            slots[key] = {
                "target": label,
                "wave": current_wave,
                "state": "running",
                "phase": current_phase or "facts",
                "rebooted": False,
                "protected": _is_protected_play(current_wave),
                "soak": "",
                "io_settle": "",
                "packages_changed": None,
                "failed": False,
                "detail": "",
            }
        else:
            rec = slots[key]
            if current_wave and not rec.get("wave"):
                rec["wave"] = current_wave
            if not _is_redacted(host) and _is_redacted(str(rec.get("target") or "")):
                rec["target"] = host
        return key, slots[key]

    def _maybe_upgrade_target(rec: dict[str, Any], hint: str) -> None:
        h = hint.strip()
        cur = str(rec.get("target") or "")
        if h and not _is_redacted(h) and (cur.startswith("wave#") or _is_redacted(cur)):
            rec["target"] = h

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if _RECAP_HEADER_RE.match(line):
            in_recap = True
            recap_seen = True
            if active_key and active_key in slots and slots[active_key]["state"] == "running":
                slots[active_key]["state"] = "done"
                slots[active_key]["phase"] = "done"
            continue

        if in_recap:
            m_recap = _RECAP_LINE_RE.match(line)
            if m_recap:
                h = m_recap.group("host")
                failed_cnt = int(m_recap.group("failed"))
                unreach_cnt = int(m_recap.group("unreachable"))
                if not _is_redacted(h):
                    _, rec = _ensure_slot(h)
                    if failed_cnt > 0 or unreach_cnt > 0:
                        rec["state"] = "failed"
                        rec["failed"] = True
                        rec["detail"] = f"failed={failed_cnt} unreachable={unreach_cnt}"
                    else:
                        rec["state"] = "done"
                        rec["phase"] = "done"
                continue
            if line.startswith("PLAY ["):
                in_recap = False
            else:
                continue

        m_play = _PLAY_RE.match(line)
        if m_play:
            if active_key and active_key in slots and slots[active_key]["state"] == "running":
                slots[active_key]["state"] = "done"
                slots[active_key]["phase"] = "done"
            play_idx += 1
            current_wave = _short_wave_label(m_play.group("name"))
            current_task = ""
            current_phase = ""
            active_key = ""
            continue

        m_task = _TASK_RE.match(line)
        if m_task:
            current_task = m_task.group("name").strip()
            current_phase = _classify_ansible_phase(current_task)
            if active_key and active_key in slots and slots[active_key]["state"] == "running":
                slots[active_key]["phase"] = current_phase
                m_th = _TASK_HOST_HINT_RE.match(current_task)
                if m_th:
                    _maybe_upgrade_target(slots[active_key], m_th.group("host"))
            continue

        m_host = _HOST_RESULT_RE.match(line)
        if m_host:
            status_word = m_host.group("status").lower()
            host = _clean_host_token(m_host.group("target"))
            if not host:
                continue
            key, rec = _ensure_slot(host)
            if active_key and active_key != key and active_key in slots:
                if slots[active_key]["state"] == "running":
                    slots[active_key]["state"] = "done"
                    slots[active_key]["phase"] = "done"
            active_key = key
            if current_wave:
                rec["wave"] = current_wave
            if current_phase:
                rec["phase"] = current_phase
            if status_word in ("fatal", "failed", "unreachable"):
                rec["state"] = "failed"
                rec["failed"] = True
                rec["detail"] = f"{status_word} at {current_task or current_phase}"
            else:
                if current_phase == "reboot" and status_word == "changed":
                    rec["rebooted"] = True
                if current_phase == "verify" and status_word in ("ok", "changed"):
                    rec["state"] = "done"
                    rec["phase"] = "done"
            continue

        if active_key and active_key in slots:
            rec = slots[active_key]
            m_soak = _SOAK_RE.search(line)
            if m_soak:
                rec["soak"] = m_soak.group(1).strip()
                m_sh = _SOAK_HOST_HINT_RE.search(rec["soak"])
                if m_sh:
                    _maybe_upgrade_target(rec, m_sh.group("host"))
                if "FAIL" in rec["soak"] or "BREACH" in rec["soak"]:
                    rec["state"] = "failed"
                    rec["failed"] = True
                    rec["detail"] = rec["soak"]
            m_settle = _SETTLE_RE.search(line)
            if m_settle:
                rec["io_settle"] = m_settle.group(1).strip()
                if "FAIL" in rec["io_settle"] or "BREACH" in rec["io_settle"]:
                    rec["state"] = "failed"
                    rec["failed"] = True
                    rec["detail"] = rec["io_settle"]
            m_pkgs = _PKGS_CHANGED_RE.search(line)
            if m_pkgs:
                rec["packages_changed"] = int(m_pkgs.group(1))

    if not slot_order and not current_wave:
        return None

    items = tuple(slots[k] for k in slot_order)
    done_count = sum(1 for it in items if it["state"] == "done")
    failed_count = sum(1 for it in items if it["state"] == "failed")
    running_items = [it for it in items if it["state"] == "running"]

    if recap_seen:
        overall_status = "failed" if failed_count > 0 else "done"
        overall_phase = "failed" if failed_count > 0 else "done"
        cur_target = running_items[-1]["target"] if running_items else (items[-1]["target"] if items else "")
    elif failed_count > 0 and not running_items:
        overall_status = "failed"
        overall_phase = "failed"
        failed_item = [it for it in items if it["state"] == "failed"][-1]
        cur_target = failed_item["target"]
    else:
        overall_status = "running"
        if running_items:
            cur_target = running_items[-1]["target"]
            overall_phase = str(running_items[-1].get("phase") or current_phase or "running")
        else:
            cur_target = items[-1]["target"] if items else ""
            overall_phase = current_phase or "running"

    effective_total = total_hosts
    if effective_total is None and recap_seen and items:
        effective_total = len(items)

    if overall_status == "done":
        detail = f"completed {done_count} host(s)"
    elif overall_status == "failed":
        detail = f"{failed_count} failed ({cur_target})" if cur_target else f"{failed_count} failed"
    elif cur_target:
        detail = f"{cur_target} [{overall_phase}]" + (f" — {current_wave}" if current_wave else "")
    else:
        detail = current_wave or "running"

    return ProgressSnapshot(
        source="ansible_log",
        kind="ansible_rolling",
        updated_at=st.st_mtime,
        heartbeat_ttl_s=heartbeat_ttl_s,
        phase=overall_phase,
        current_wave=current_wave,
        current_target=cur_target,
        completed=done_count,
        total=effective_total,
        failed=failed_count,
        detail=detail,
        log_path=str(path),
        items=items,
        status=overall_status,
    )


def discover_fallback_ansible_log(lane_id: str | None) -> Path | None:
    """Locate a conventional /tmp/<lane_id>-roll.log fallback if present and non-empty."""
    if not lane_id:
        return None
    safe_id = re.sub(r"[^a-zA-Z0-9_.-]+", "", lane_id.strip())
    if not safe_id:
        return None
    candidates = (
        Path("/tmp") / f"{safe_id}-roll.log",
        Path("/tmp") / f"{safe_id}-rolling.log",
    )
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def resolve_lane_progress(
    worktree: str | Path | None,
    *,
    lane_id: str | None = None,
    ansible_log: str | Path | None = None,
    total_hosts: int | None = None,
    heartbeat_ttl_s: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
    allow_fallback_log: bool = True,
) -> ProgressSnapshot | None:
    """Resolve live progress from an explicit log, .factory/progress.json, or fallback roll log."""
    if ansible_log is not None:
        return parse_ansible_rolling_log(
            ansible_log,
            total_hosts=total_hosts,
            heartbeat_ttl_s=heartbeat_ttl_s,
        )

    snap: ProgressSnapshot | None = None
    if worktree is not None:
        snap = read_progress(worktree)
        if snap is not None:
            if snap.log_path and not snap.items:
                parsed = parse_ansible_rolling_log(
                    snap.log_path,
                    total_hosts=total_hosts if total_hosts is not None else snap.total,
                    heartbeat_ttl_s=snap.heartbeat_ttl_s,
                )
                if parsed is not None:
                    updated_at = max(snap.updated_at, parsed.updated_at)
                    return ProgressSnapshot(
                        source=snap.source,
                        kind=snap.kind or parsed.kind,
                        updated_at=updated_at,
                        heartbeat_ttl_s=snap.heartbeat_ttl_s,
                        phase=snap.phase or parsed.phase,
                        current_wave=snap.current_wave or parsed.current_wave,
                        current_target=snap.current_target or parsed.current_target,
                        completed=max(snap.completed, parsed.completed),
                        total=total_hosts if total_hosts is not None else (snap.total or parsed.total),
                        failed=max(snap.failed, parsed.failed),
                        detail=snap.detail or parsed.detail,
                        log_path=snap.log_path,
                        items=parsed.items,
                        status=snap.status if snap.status != "running" else parsed.status,
                    )
            if total_hosts is not None and snap.total is None:
                return ProgressSnapshot(
                    source=snap.source,
                    kind=snap.kind,
                    updated_at=snap.updated_at,
                    heartbeat_ttl_s=snap.heartbeat_ttl_s,
                    phase=snap.phase,
                    current_wave=snap.current_wave,
                    current_target=snap.current_target,
                    completed=snap.completed,
                    total=total_hosts,
                    failed=snap.failed,
                    detail=snap.detail,
                    log_path=snap.log_path,
                    items=snap.items,
                    status=snap.status,
                )
            return snap

    if allow_fallback_log and lane_id:
        fallback = discover_fallback_ansible_log(lane_id)
        if fallback is not None:
            return parse_ansible_rolling_log(
                fallback,
                total_hosts=total_hosts,
                heartbeat_ttl_s=heartbeat_ttl_s,
            )
    return None


def render_progress_report(
    snap: ProgressSnapshot,
    *,
    lane_id: str | None = None,
    now: float | None = None,
) -> str:
    """Render a human-readable live progress table for CLI / --watch output."""
    ref = time.time() if now is None else now
    age_s = snap.age_seconds(now=ref)
    if snap.is_stalled(now=ref):
        state_badge = f"STALLED ({_fmt_age(age_s)} > {_fmt_age(snap.heartbeat_ttl_s)} TTL)"
    elif snap.is_failed:
        state_badge = f"FAILED ({snap.failed} error(s))"
    elif snap.is_done:
        state_badge = "DONE"
    else:
        state_badge = f"RUNNING (heartbeat {_fmt_age(age_s)} ago, TTL {_fmt_age(snap.heartbeat_ttl_s)})"

    title = f"=== PROGRESS: {lane_id} ===" if lane_id else "=== PROGRESS ==="
    lines = [
        title,
        f"Status: {state_badge} | Source: {snap.source} ({snap.kind})",
        f"Count:  {snap.count_label()} completed"
        + (f" | Failed: {snap.failed}" if snap.failed else "")
        + (f" | Current: {snap.current_target} [{snap.phase}]" if snap.current_target else (f" | Phase: {snap.phase}" if snap.phase else "")),
    ]
    if snap.current_wave:
        lines.append(f"Wave:   {snap.current_wave}")
    if snap.log_path:
        lines.append(f"Log:    {snap.log_path}")

    if snap.items:
        lines.append("")
        lines.append(f"{'#':<3} {'TARGET':<22} {'STATE':<8} {'PHASE':<12} {'REBOOT':<10} {'NOTES'}")
        lines.append("-" * 92)
        state_icon = {"done": "✓ done", "running": "▶ run", "failed": "✗ fail", "pending": "· wait"}
        for idx, it in enumerate(snap.items, start=1):
            target = str(it.get("target") or "-")[:22]
            st_raw = str(it.get("state") or "running")
            st_lbl = state_icon.get(st_raw, st_raw)[:8]
            phase = str(it.get("phase") or "-")[:12]
            if it.get("rebooted"):
                reboot_lbl = "rebooted"
            elif it.get("protected"):
                reboot_lbl = "protected"
            else:
                reboot_lbl = "-"
            notes_parts: list[str] = []
            if it.get("soak"):
                notes_parts.append(str(it["soak"]))
            if it.get("io_settle"):
                notes_parts.append(str(it["io_settle"]))
            if it.get("detail") and it["detail"] not in notes_parts:
                notes_parts.append(str(it["detail"]))
            if not notes_parts and it.get("wave"):
                notes_parts.append(str(it["wave"]))
            notes = " | ".join(notes_parts)[:60]
            lines.append(f"{idx:<3} {target:<22} {st_lbl:<8} {phase:<12} {reboot_lbl:<10} {notes}")
    elif snap.detail:
        lines.append(f"Detail: {snap.detail}")

    return "\n".join(lines)
