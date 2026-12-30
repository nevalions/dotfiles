"""Pure reboot-detection, network grace, lock audit, and safe lane-resume helpers."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .ledger import FactoryLedger, LaneRecord
from .releases import read_boot_id

DEFAULT_BOOT_NETWORK_GRACE_SECONDS = 60.0
DEFAULT_NETWORK_PROBE_HOST = "git.butakov.su"
DEFAULT_NETWORK_PROBE_PORT = 2222
DEFAULT_NETWORK_PROBE_TIMEOUT_S = 2.5
DEFAULT_NETWORK_POLL_INTERVAL_S = 1.0

_FALSE_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "off", "no"})
_BLOCKING_ARTIFACTS: tuple[str, ...] = (
    "blocker.json",
    "intake_questions.json",
    "operator_decision.json",
)
_SAFE_READONLY_DELIVER_STATUSES: frozenset[str] = frozenset(
    {"delivered", "pushed_branch", "pr_open", "pr_ci_passed"}
)


def auto_recover_on_boot_enabled() -> bool:
    """Return False only when FACTORY_AUTO_RECOVER_ON_BOOT is explicitly disabled."""
    raw = str(os.environ.get("FACTORY_AUTO_RECOVER_ON_BOOT", "1")).strip().lower()
    if not raw:
        return True
    return raw not in _FALSE_ENV_VALUES


def resolve_boot_network_grace_seconds() -> float:
    """Return the post-reboot network grace window in seconds (clamped >= 0.0)."""
    raw = os.environ.get("FACTORY_BOOT_NETWORK_GRACE_SECONDS")
    if raw is None or not str(raw).strip():
        return DEFAULT_BOOT_NETWORK_GRACE_SECONDS
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return DEFAULT_BOOT_NETWORK_GRACE_SECONDS


def detect_boot_transition(
    ledger: FactoryLedger,
    *,
    current_boot_id: str | None = None,
) -> tuple[bool, str, str | None]:
    """Compare current boot ID with persisted runtime_meta['last_boot_id'] (read-only).

    First-ever run (when ``prev_boot_id`` is ``None`` or empty) returns
    ``boot_changed=False`` so initial DB creation never triggers a reboot storm.
    """
    cur_boot_id = str(current_boot_id if current_boot_id is not None else read_boot_id()).strip()
    prev_raw = ledger.get_runtime_meta("last_boot_id")
    prev_boot_id = str(prev_raw).strip() if prev_raw is not None and str(prev_raw).strip() else None
    boot_changed = bool(prev_boot_id and cur_boot_id and prev_boot_id != cur_boot_id)
    return boot_changed, cur_boot_id, prev_boot_id


def is_in_boot_network_grace(
    boot_detected_mono: float | None,
    *,
    now_mono: float | None = None,
    grace_s: float | None = None,
) -> bool:
    """Return True while elapsed monotonic time since boot detection is below grace_s."""
    if boot_detected_mono is None:
        return False
    effective_grace = resolve_boot_network_grace_seconds() if grace_s is None else max(0.0, float(grace_s))
    if effective_grace <= 0.0:
        return False
    now = time.monotonic() if now_mono is None else float(now_mono)
    elapsed = now - float(boot_detected_mono)
    return 0.0 <= elapsed < effective_grace


def _default_network_probe(
    host: str = DEFAULT_NETWORK_PROBE_HOST,
    port: int = DEFAULT_NETWORK_PROBE_PORT,
    timeout_s: float = DEFAULT_NETWORK_PROBE_TIMEOUT_S,
) -> bool:
    """Best-effort DNS + TCP reachability probe that never raises or mutates global state."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            return False
        af, socktype, proto, _canonname, sa = infos[0]
        sock = socket.socket(af, socktype, proto)
        try:
            sock.settimeout(timeout_s)
            sock.connect(sa)
            return True
        finally:
            sock.close()
    except OSError:
        return False


def wait_for_network_ready(
    *,
    grace_s: float | None = None,
    probe_fn: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_mono: Callable[[], float] = time.monotonic,
    poll_interval_s: float = DEFAULT_NETWORK_POLL_INTERVAL_S,
) -> dict[str, Any]:
    """Poll DNS/TCP reachability up to grace_s without raising."""
    effective_grace = resolve_boot_network_grace_seconds() if grace_s is None else max(0.0, float(grace_s))
    probe = probe_fn or _default_network_probe
    start = float(now_mono())
    attempts = 0
    while True:
        attempts += 1
        try:
            if probe():
                return {
                    "ready": True,
                    "elapsed_s": max(0.0, float(now_mono()) - start),
                    "attempts": attempts,
                }
        except Exception:
            pass
        elapsed = max(0.0, float(now_mono()) - start)
        if elapsed >= effective_grace:
            return {
                "ready": False,
                "elapsed_s": elapsed,
                "attempts": attempts,
            }
        remaining = effective_grace - elapsed
        sleep_fn(min(max(0.0, float(poll_interval_s)), remaining))


def audit_worktree_index_lock(worktree_path: Path) -> str | None:
    """Return index.lock path if present inside a normal or linked git worktree (read-only)."""
    wt = Path(worktree_path)
    dot_git = wt / ".git"
    if not dot_git.exists():
        return None
    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("gitdir:"):
                raw_target = stripped[len("gitdir:"):].strip()
                if raw_target:
                    target = Path(raw_target)
                    git_dir = target if target.is_absolute() else (wt / target)
                break
    if git_dir is None:
        return None
    lock_path = git_dir / "index.lock"
    if lock_path.exists():
        return str(lock_path)
    return None


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _wiki_delta_receipt_id(fdir: Path) -> str:
    doc = _read_json_safe(fdir / "wiki_delta.json")
    for key in ("receipt_id", "receipt", "id"):
        val = doc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _any_pane_active_or_blocked(lane: LaneRecord, agent_statuses: Mapping[str, str]) -> bool:
    for pane_id in (lane.orch_pane, lane.brain_pane, lane.build_pane):
        if not pane_id:
            continue
        status = str(agent_statuses.get(str(pane_id)) or "").strip().lower()
        if status in ("working", "blocked"):
            return True
    return False


def classify_lane_for_boot_recovery(
    lane: LaneRecord,
    *,
    fdir: Path,
    agent_statuses: Mapping[str, str],
    current_boot_id: str,
    wiki_queue_receipts: set[str] | None = None,
) -> dict[str, Any]:
    """Classify a lane for post-reboot recovery while enforcing all hard guardrails."""
    meta = lane.pipeline_meta if isinstance(lane.pipeline_meta, Mapping) else {}
    stage = str(lane.stage or "").strip().lower()
    wt_path = Path(fdir).parent

    def _result(
        action: str,
        reason: str,
        *,
        target_role: str | None = None,
        next_action: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "lane_id": lane.lane_id,
            "stage": stage,
            "action": action,
            "reason": reason,
            "target_role": target_role,
            "next_action": next_action,
        }
        if extra:
            payload.update(extra)
        return payload

    if lane.status != "RUN":
        return _result("skip", "not_run")
    if meta.get("no_auto_recover"):
        return _result("skip", "no_auto_recover")
    if meta.get("hold") or bool(getattr(lane, "hold", False)):
        return _result("skip", "held")
    if meta.get("startup_intake_pending"):
        return _result("skip", "startup_intake_pending")
    cur_boot = str(current_boot_id or "").strip()
    if cur_boot and str(meta.get("last_recovered_boot_id") or "").strip() == cur_boot:
        return _result("skip", "already_recovered_this_boot")
    if _any_pane_active_or_blocked(lane, agent_statuses):
        return _result("skip", "pane_active_or_blocked")
    if not wt_path.exists():
        return _result("escalate_ceo", "missing_worktree", extra={"worktree_path": str(wt_path)})
    for art in _BLOCKING_ARTIFACTS:
        if (fdir / art).is_file():
            return _result("skip", "pending_human_or_blocker", extra={"artifact": art})
    index_lock = audit_worktree_index_lock(wt_path)
    if index_lock:
        return _result("escalate_ceo", "git_index_lock", extra={"index_lock": index_lock})

    if stage == "plan":
        target_role = "orch" if lane.orch_pane else "brain"
        if (fdir / "plan.md").is_file():
            return _result(
                "resume",
                "plan_artifact_present",
                target_role=target_role,
                next_action="verify .factory/plan.md and advance stage without re-running intake/plan",
            )
        return _result(
            "resume",
            "stage_plan",
            target_role=target_role,
            next_action="re-read .factory/task.json, recover any lost intake/subagent context, and write .factory/plan.md without duplicating external writes",
        )

    if stage == "implement":
        if lane.repair_rounds > 0 and (fdir / "review.md").is_file():
            next_action = "inspect dirty edits and .factory/review.md, apply any remaining fixes, re-run verification checks, and freeze candidate"
        else:
            next_action = "inspect dirty edits and .factory/progress.json (do not blindly re-apply), re-run required verification checks covering any killed background tasks, and freeze candidate"
        return _result(
            "resume",
            "stage_implement",
            target_role="build",
            next_action=next_action,
        )

    if stage == "review":
        if (fdir / "review.md").is_file():
            next_action = "verify .factory/review.md matches the current candidate.json candidate_sha256 before advancing"
        else:
            next_action = "review .factory/preflight.json and .factory/diff.patch (read-only) and write .factory/review.md"
        return _result(
            "resume",
            "stage_review",
            target_role="brain",
            next_action=next_action,
        )

    if stage == "deliver":
        delivery_doc = _read_json_safe(fdir / "delivery.json")
        d_status = str(delivery_doc.get("status") or "").strip().lower()
        delivery_style = str(lane.delivery_style or "").strip().lower()
        if d_status in _SAFE_READONLY_DELIVER_STATUSES and not (
            delivery_style == "local_squash" and d_status != "delivered"
        ):
            return _result(
                "resume",
                "deliver_read_only_watch",
                target_role="build",
                next_action=f"verify existing .factory/delivery.json (status={d_status}) read-only and do NOT re-run push/merge",
                extra={"delivery_status": d_status},
            )
        return _result(
            "escalate_ceo",
            "ambiguous_deliver_after_reboot",
            extra={"delivery_style": delivery_style, "delivery_status": d_status or None},
        )

    if stage == "closeout":
        has_closeout = (fdir / "closeout.json").is_file()
        receipt_id = _wiki_delta_receipt_id(fdir)
        known_receipts = wiki_queue_receipts or set()
        receipt_enqueued = bool(receipt_id and receipt_id in known_receipts)
        if has_closeout or receipt_enqueued:
            return _result(
                "resume",
                "closeout_already_recorded",
                target_role="brain",
                next_action="verify .factory/closeout.json and Honcho readback, and do NOT re-enqueue wiki_delta.json",
                extra={"wiki_receipt_enqueued": receipt_enqueued, "has_closeout": has_closeout},
            )
        return _result(
            "resume",
            "stage_closeout",
            target_role="brain",
            next_action="inspect .factory/delivery.json, verify Honcho readback and wiki queue state without duplicating writes, and write .factory/closeout.json",
        )

    return _result("skip", "unsupported_stage")


def build_reboot_recovery_prompt(boot_id: str, stage: str, next_action: str) -> str:
    """Build a concise, reboot-aware prompt that prevents duplicated side effects."""
    short_boot = str(boot_id or "").strip()[:8] or "unknown"
    clean_stage = str(stage or "unknown").strip() or "unknown"
    clean_action = str(next_action or "resume safely").strip()
    return (
        f"[REBOOT RECOVERY boot={short_boot}] Host reboot interrupted your previous turn "
        "(any subagents or background shell tasks were killed).\n"
        f"Before continuing stage `{clean_stage}`:\n"
        "1. Inspect `git status`, `git diff --stat`, and `.factory/` artifacts "
        "(`task.json`, `plan.md`, `progress.json`, `review.md`, `delivery.json`, `closeout.json`).\n"
        "2. Do NOT duplicate already-completed edits, pushes, PRs, or wiki/Honcho writes.\n"
        f"3. Resume: {clean_action} and verify required checks before advancing."
    )
