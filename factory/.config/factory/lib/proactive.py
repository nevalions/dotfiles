"""Proactive Factory agent policy, deterministic tick evaluator, and executor (Herdr-native)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from .beads import BeadIssue, _extract_issue_list, _extract_json, _issue_from_dict
from .fleet import RemoteHostSnapshot, run_remote_factory_json, split_machine_key
from .ledger import EventRecord, FactoryLedger, LaneRecord, ReleaseRecord

VALID_PROACTIVE_MODES: frozenset[str] = frozenset({"propose", "propose_and_labeled", "auto_spawn"})
DEFAULT_AUTO_SPAWN_LABEL = "auto-factory"
DEFAULT_POLL_INTERVAL_S = 300.0
DEFAULT_COOLDOWN_S = 3600.0
TERMINAL_LANE_STATUSES: frozenset[str] = frozenset({"DONE", "CLEANED", "CANCELLED"})


@dataclass(frozen=True)
class ProactiveConfig:
    """Standing policy for the Herdr-orchestrated Proactive Factory agent."""

    enabled: bool = False
    paused: bool = False
    mode: str = "propose_and_labeled"
    auto_spawn_label: str = DEFAULT_AUTO_SPAWN_LABEL
    allow_repos: tuple[str, ...] = ()
    max_auto_lanes: int = 2
    max_proposals_per_tick: int = 3
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    cooldown_seconds: float = DEFAULT_COOLDOWN_S
    preferred_worker: str = ""
    quiet_hours: tuple[int, int] | None = None
    model: str = "gemini-4-neon-high"

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "paused": self.paused,
            "mode": self.mode,
            "auto_spawn_label": self.auto_spawn_label,
            "allow_repos": list(self.allow_repos),
            "max_auto_lanes": self.max_auto_lanes,
            "max_proposals_per_tick": self.max_proposals_per_tick,
            "poll_interval_s": self.poll_interval_s,
            "cooldown_seconds": self.cooldown_seconds,
            "preferred_worker": self.preferred_worker,
            "quiet_hours": list(self.quiet_hours) if self.quiet_hours is not None else None,
            "model": self.model,
        }


@dataclass(frozen=True)
class ProactiveCandidate:
    """Single Bead candidate considered by the proactive agent."""

    issue_id: str
    title: str
    priority: int
    status: str
    repo: str
    repo_path: str
    machine: str = ""
    labels: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""

    def dedupe_key(self) -> str:
        prefix = f"{self.machine}:" if self.machine else ""
        return f"{prefix}{self.repo}:{self.issue_id}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProactiveTickPlan:
    """Pure, deterministic output of `evaluate_proactive_tick`."""

    skipped: bool = False
    skip_reason: str = ""
    active_lanes: int = 0
    available_slots: int = 0
    spawn_actions: tuple[ProactiveCandidate, ...] = ()
    proposals: tuple[ProactiveCandidate, ...] = ()
    release_alerts: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "active_lanes": self.active_lanes,
            "available_slots": self.available_slots,
            "spawn_actions": [c.to_dict() for c in self.spawn_actions],
            "proposals": [c.to_dict() for c in self.proposals],
            "release_alerts": list(self.release_alerts),
        }


def default_proactive_config_path() -> Path:
    env_path = os.environ.get("FACTORY_PROACTIVE_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "proactive.json"


def _norm_repos(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def _parse_quiet_hours(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            start_h = int(raw[0]) % 24
            end_h = int(raw[1]) % 24
            return (start_h, end_h)
        except (TypeError, ValueError):
            return None
    return None


def load_proactive_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> ProactiveConfig:
    """Load proactive policy from disk with environment overrides."""
    active_env = os.environ if env is None else env
    path = Path(config_path).expanduser() if config_path is not None else default_proactive_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    enabled = bool(data.get("enabled", False))
    paused = bool(data.get("paused", False))
    env_paused = active_env.get("FACTORY_PROACTIVE_PAUSED", "").strip().lower()
    if env_paused in ("1", "true", "yes", "on"):
        paused = True
    elif env_paused in ("0", "false", "no", "off"):
        paused = False

    raw_mode = active_env.get("FACTORY_PROACTIVE_MODE", "").strip().lower() or str(data.get("mode") or "propose_and_labeled").strip().lower()
    mode = raw_mode if raw_mode in VALID_PROACTIVE_MODES else "propose_and_labeled"

    label = str(data.get("auto_spawn_label") or DEFAULT_AUTO_SPAWN_LABEL).strip() or DEFAULT_AUTO_SPAWN_LABEL
    allow_repos = _norm_repos(data.get("allow_repos"))
    try:
        max_auto_lanes = max(0, int(data.get("max_auto_lanes", 2)))
    except (TypeError, ValueError):
        max_auto_lanes = 2
    try:
        max_proposals = max(0, int(data.get("max_proposals_per_tick", 3)))
    except (TypeError, ValueError):
        max_proposals = 3
    try:
        poll_interval_s = max(30.0, float(data.get("poll_interval_s", DEFAULT_POLL_INTERVAL_S)))
    except (TypeError, ValueError):
        poll_interval_s = DEFAULT_POLL_INTERVAL_S
    try:
        cooldown_s = max(60.0, float(data.get("cooldown_seconds", DEFAULT_COOLDOWN_S)))
    except (TypeError, ValueError):
        cooldown_s = DEFAULT_COOLDOWN_S

    preferred_worker = str(data.get("preferred_worker") or "").strip()
    quiet_hours = _parse_quiet_hours(data.get("quiet_hours"))
    model = str(data.get("model") or "gemini-4-neon-high").strip() or "gemini-4-neon-high"

    return ProactiveConfig(
        enabled=enabled,
        paused=paused,
        mode=mode,
        auto_spawn_label=label,
        allow_repos=allow_repos,
        max_auto_lanes=max_auto_lanes,
        max_proposals_per_tick=max_proposals,
        poll_interval_s=poll_interval_s,
        cooldown_seconds=cooldown_s,
        preferred_worker=preferred_worker,
        quiet_hours=quiet_hours,
        model=model,
    )


def save_proactive_config(cfg: ProactiveConfig, config_path: Path | None = None) -> Path:
    """Atomically save `proactive.json`."""
    path = Path(config_path).expanduser() if config_path is not None else default_proactive_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def is_in_quiet_hours(quiet_hours: tuple[int, int] | None, *, now_hour: int | None = None) -> bool:
    """Return True if `now_hour` falls inside `[start_h, end_h)` (supports wrap-around midnight)."""
    if quiet_hours is None:
        return False
    start_h, end_h = quiet_hours
    if start_h == end_h:
        return False
    hour = datetime.now().hour if now_hour is None else int(now_hour) % 24
    if start_h < end_h:
        return start_h <= hour < end_h
    return hour >= start_h or hour < end_h


def list_labeled_ready_beads(
    repo_root: str | Path,
    label: str,
    *,
    timeout: float = 10.0,
) -> list[BeadIssue]:
    """Query open/ready beads in `repo_root` carrying `label`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)
    try:
        proc = subprocess.run(
            ["bd", "ready", "--label", label, "--limit", "20", "--json"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    parsed = _extract_json(proc.stdout)
    issues: list[BeadIssue] = []
    for item in _extract_issue_list(parsed):
        if not item.get("id"):
            continue
        issues.append(_issue_from_dict(item, repo=repo_name, repo_path=repo_path))
    return issues


def _repo_matches_allowlist(candidate: ProactiveCandidate, allow_repos: tuple[str, ...]) -> bool:
    if not allow_repos:
        return False
    base_repo = candidate.repo.split("/", 1)[-1]
    _, raw_path = split_machine_key(candidate.repo_path)
    for allowed in allow_repos:
        if allowed in (candidate.repo, base_repo, candidate.repo_path, raw_path):
            return True
    return False


def evaluate_proactive_tick(
    cfg: ProactiveConfig,
    *,
    candidates: Sequence[ProactiveCandidate],
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord] = (),
    recent_events: Sequence[EventRecord] = (),
    now: float | None = None,
    now_hour: int | None = None,
) -> ProactiveTickPlan:
    """Pure policy evaluation selecting bounded auto-spawns and proposals."""
    ref_now = time.time() if now is None else float(now)
    if not cfg.enabled:
        return ProactiveTickPlan(skipped=True, skip_reason="disabled")
    if cfg.paused:
        return ProactiveTickPlan(skipped=True, skip_reason="paused")
    if is_in_quiet_hours(cfg.quiet_hours, now_hour=now_hour):
        return ProactiveTickPlan(skipped=True, skip_reason="quiet_hours")

    active_lanes_list = [ln for ln in lanes if ln.status not in TERMINAL_LANE_STATUSES]
    active_count = len(active_lanes_list)
    available_slots = max(0, cfg.max_auto_lanes - active_count)

    active_issue_keys: set[tuple[str, str]] = set()
    active_issue_ids: set[str] = set()
    for ln in active_lanes_list:
        active_issue_keys.add((ln.machine or "", ln.issue_id))
        active_issue_ids.add(ln.issue_id)

    recent_proposed_keys: set[str] = set()
    recent_spawned_keys: set[str] = set()
    for ev in recent_events:
        if ref_now - ev.created_at > cfg.cooldown_seconds:
            continue
        key = str(ev.payload.get("dedupe_key") or "")
        if not key:
            continue
        if ev.kind == "proactive_proposal":
            recent_proposed_keys.add(key)
        elif ev.kind == "proactive_spawn":
            recent_spawned_keys.add(key)

    eligible: list[ProactiveCandidate] = []
    seen_keys: set[str] = set()
    for cand in candidates:
        status_l = cand.status.strip().lower()
        if status_l not in ("open", "ready"):
            continue
        if (cand.machine or "", cand.issue_id) in active_issue_keys or cand.issue_id in active_issue_ids:
            continue
        dkey = cand.dedupe_key()
        if dkey in seen_keys:
            continue
        seen_keys.add(dkey)
        eligible.append(cand)

    eligible.sort(key=lambda c: (c.priority, c.issue_id))

    spawn_actions: list[ProactiveCandidate] = []
    spawned_keys: set[str] = set()
    if available_slots > 0 and cfg.mode in ("propose_and_labeled", "auto_spawn"):
        for cand in eligible:
            if len(spawn_actions) >= available_slots:
                break
            dkey = cand.dedupe_key()
            if dkey in recent_spawned_keys:
                continue
            has_label = cfg.auto_spawn_label in cand.labels
            if cfg.mode == "propose_and_labeled":
                if not has_label:
                    continue
                if cfg.allow_repos and not _repo_matches_allowlist(cand, cfg.allow_repos):
                    continue
            elif cfg.mode == "auto_spawn":
                if not _repo_matches_allowlist(cand, cfg.allow_repos):
                    continue
            spawn_actions.append(cand)
            spawned_keys.add(dkey)

    proposals: list[ProactiveCandidate] = []
    if cfg.max_proposals_per_tick > 0:
        for cand in eligible:
            if len(proposals) >= cfg.max_proposals_per_tick:
                break
            dkey = cand.dedupe_key()
            if dkey in spawned_keys or dkey in recent_spawned_keys or dkey in recent_proposed_keys:
                continue
            if cand.priority <= 2:
                proposals.append(cand)

    release_alerts: list[dict[str, Any]] = []
    for rel in releases:
        if rel.status in ("ci_failed", "deploy_failed", "rollout_failed", "await_deploy_approval"):
            release_alerts.append(
                {
                    "release_id": rel.release_id,
                    "repo_name": rel.repo_name,
                    "status": rel.status,
                    "machine": rel.machine,
                    "error_summary": rel.error_summary or rel.rollout_detail or "",
                }
            )

    return ProactiveTickPlan(
        skipped=False,
        active_lanes=active_count,
        available_slots=available_slots,
        spawn_actions=tuple(spawn_actions),
        proposals=tuple(proposals),
        release_alerts=tuple(release_alerts),
    )


def gather_proactive_candidates(
    local_beads_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
    *,
    auto_spawn_label: str = DEFAULT_AUTO_SPAWN_LABEL,
    labeled_reader: Callable[[str | Path, str], list[BeadIssue]] | None = None,
) -> list[ProactiveCandidate]:
    """Build unified candidate list from local + connected fleet beads (works offline too)."""
    reader = labeled_reader or list_labeled_ready_beads
    labeled_ids_by_repo: dict[str, set[str]] = {}
    for repo_path in local_beads_snapshot.get("repo_paths") or []:
        rpath = str(repo_path)
        found = reader(rpath, auto_spawn_label)
        if found:
            labeled_ids_by_repo[rpath] = {b.id for b in found}

    out: list[ProactiveCandidate] = []
    for issue in local_beads_snapshot.get("issues") or []:
        if not isinstance(issue, BeadIssue):
            continue
        labels: tuple[str, ...] = (auto_spawn_label,) if issue.id in labeled_ids_by_repo.get(issue.repo_path, set()) else ()
        out.append(
            ProactiveCandidate(
                issue_id=issue.id,
                title=issue.title,
                priority=issue.priority,
                status=issue.status,
                repo=issue.repo,
                repo_path=issue.repo_path,
                machine="",
                labels=labels,
                created_at=issue.created_at,
                updated_at=issue.updated_at,
            )
        )

    for snap in remote_snapshots:
        if not snap.ok:
            continue
        rb = snap.beads_snapshot or {}
        for issue in rb.get("issues") or []:
            if not isinstance(issue, BeadIssue):
                continue
            out.append(
                ProactiveCandidate(
                    issue_id=issue.id,
                    title=issue.title,
                    priority=issue.priority,
                    status=issue.status,
                    repo=issue.repo,
                    repo_path=issue.repo_path,
                    machine=snap.machine,
                    labels=(),
                    created_at=issue.created_at,
                    updated_at=issue.updated_at,
                )
            )
    return out


def execute_proactive_plan(
    plan: ProactiveTickPlan,
    *,
    ledger: FactoryLedger,
    spawn_local_fn: Callable[[str, str], dict[str, Any]],
    spawn_remote_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    notify_agent_fn: Callable[[str], bool] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute a `ProactiveTickPlan` safely, recording audit events in `ledger`."""
    if plan.skipped:
        return {"skipped": True, "reason": plan.skip_reason, "spawned": [], "proposed": []}

    spawned: list[dict[str, Any]] = []
    errors: list[str] = []

    for cand in plan.spawn_actions:
        remote_machine, raw_path = split_machine_key(cand.repo_path)
        target_machine = cand.machine or remote_machine
        if dry_run:
            spawned.append({"issue_id": cand.issue_id, "repo": cand.repo, "machine": target_machine or "local", "dry_run": True})
            continue
        try:
            if target_machine:
                if spawn_remote_fn is not None:
                    res = spawn_remote_fn(target_machine, raw_path or cand.repo_path, cand.issue_id)
                else:
                    res = run_remote_factory_json(
                        target_machine,
                        ["spawn", "--repo", raw_path or cand.repo_path, cand.issue_id, "--no-focus"],
                        timeout_s=45.0,
                    )
            else:
                res = spawn_local_fn(cand.repo_path, cand.issue_id)
            ledger.record_event(
                "proactive_spawn",
                {
                    "dedupe_key": cand.dedupe_key(),
                    "issue_id": cand.issue_id,
                    "repo": cand.repo,
                    "machine": target_machine or "local",
                    "result": res,
                },
            )
            spawned.append({"issue_id": cand.issue_id, "repo": cand.repo, "machine": target_machine or "local", "result": res})
        except Exception as exc:
            errors.append(f"spawn {cand.dedupe_key()}: {exc}")

    proposed: list[dict[str, Any]] = []
    if plan.proposals or plan.release_alerts:
        digest = {
            "event": "PROACTIVE_DIGEST",
            "proposals": [p.to_dict() for p in plan.proposals],
            "release_alerts": list(plan.release_alerts),
            "spawned": spawned,
        }
        delivered = False
        if not dry_run and notify_agent_fn is not None:
            try:
                delivered = bool(notify_agent_fn(f"PROACTIVE_DIGEST {json.dumps(digest, ensure_ascii=False, sort_keys=True)}"))
            except Exception as exc:
                errors.append(f"notify proactive agent: {exc}")
        for prop in plan.proposals:
            proposed.append(prop.to_dict())
            if not dry_run:
                ledger.record_event(
                    "proactive_proposal",
                    {
                        "dedupe_key": prop.dedupe_key(),
                        "issue_id": prop.issue_id,
                        "repo": prop.repo,
                        "machine": prop.machine or "local",
                        "delivered": delivered,
                    },
                )

    return {
        "skipped": False,
        "active_lanes": plan.active_lanes,
        "available_slots": plan.available_slots,
        "spawned": spawned,
        "proposed": proposed,
        "release_alerts": list(plan.release_alerts),
        "errors": errors,
    }
