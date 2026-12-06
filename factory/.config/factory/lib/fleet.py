"""Federated Master HQ and multi-machine fleet coordination over `herdr-core` (`hc`)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from .beads import (
    BeadDetail,
    BeadIssue,
    collect_local_beads,
    discover_local_bead_repos,
    list_labeled_ready_beads,
)
from .herdr_backends import HerdrError, run_cli
from .ledger import AlertRecord, EventRecord, FactoryLedger, LaneRecord, ReleaseRecord
from .progress import ProgressSnapshot, resolve_lane_progress

DEFAULT_FLEET_CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "fleet.json"
VALID_ROLES: frozenset[str] = frozenset({"standalone", "master", "worker"})
DEFAULT_POLL_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class FleetConfig:
    """Host role and federation settings for multi-machine Factory HQ."""

    role: str = "standalone"
    host_name: str = ""
    master: str | None = None
    machines: tuple[str, ...] = ()
    allow_machines: tuple[str, ...] = ()
    auto_discover_hc: bool = True
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S

    def resolved_host_name(self) -> str:
        return self.host_name.strip() or socket.gethostname()

    def is_master(self) -> bool:
        return self.role == "master"

    def is_worker(self) -> bool:
        return self.role == "worker"

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "host_name": self.resolved_host_name(),
            "master": self.master,
            "machines": list(self.machines),
            "allow_machines": list(self.allow_machines),
            "auto_discover_hc": self.auto_discover_hc,
            "poll_timeout_s": self.poll_timeout_s,
        }


@dataclass(frozen=True)
class FleetMachine:
    """Remote machine known to `hc machine ls` or configured in `fleet.json`."""

    name: str
    state: str
    target: str = ""
    via: bool = False
    temporary: bool = False
    keeps_running_after_logout: bool | None = None
    why: str = ""

    @property
    def connected(self) -> bool:
        return self.state == "connected"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state,
            "connected": self.connected,
            "target": self.target,
            "via": self.via,
            "keeps_running_after_logout": self.keeps_running_after_logout,
            "why": self.why,
        }


@dataclass
class RemoteHostSnapshot:
    """Deserialized Factory state fetched from one remote machine."""

    machine: str
    state: str
    ok: bool
    role: str = "unknown"
    host_name: str = ""
    ts: float = 0.0
    error: str = ""
    lanes: list[LaneRecord] = field(default_factory=list)
    releases: list[ReleaseRecord] = field(default_factory=list)
    open_alerts: list[AlertRecord] = field(default_factory=list)
    recent_events: list[EventRecord] = field(default_factory=list)
    beads_snapshot: dict[str, Any] = field(default_factory=dict)
    agent_statuses: dict[str, str] = field(default_factory=dict)
    progress: dict[str, ProgressSnapshot] = field(default_factory=dict)
    pending_ceo_packets: list[dict[str, Any]] = field(default_factory=list)
    wiki_lock: dict[str, Any] | None = None

    def summary_dict(self) -> dict[str, Any]:
        active_lanes = sum(1 for ln in self.lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED"))
        blocked_lanes = sum(
            1
            for ln in self.lanes
            if ln.status in ("BLOCKED", "NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE", "AWAIT_INTAKE", "WAIT_WIKI_LOCK", "ESCALATED")
        )
        open_beads = len(self.beads_snapshot.get("issues") or [])
        active_releases = sum(1 for r in self.releases if r.status not in ("ci_green", "deployed", "skipped"))
        return {
            "machine": self.machine,
            "host_name": self.host_name or self.machine,
            "role": self.role,
            "state": self.state,
            "ok": self.ok,
            "error": self.error,
            "active_lanes": active_lanes,
            "total_lanes": len(self.lanes),
            "blocked_lanes": blocked_lanes,
            "open_alerts": len(self.open_alerts),
            "open_beads": open_beads,
            "active_releases": active_releases,
            "pending_ceo_packets": len(self.pending_ceo_packets),
            "ts": self.ts,
        }


def default_fleet_config_path() -> Path:
    env_path = os.environ.get("FACTORY_FLEET_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "fleet.json"


def _norm_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.append(s)
    return tuple(seen)


def load_fleet_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> FleetConfig:
    """Load fleet config from disk and apply environment variable overrides."""
    active_env = os.environ if env is None else env
    path = Path(config_path).expanduser() if config_path is not None else default_fleet_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    raw_role = active_env.get("FACTORY_FLEET_ROLE", "").strip().lower() or str(data.get("role") or "standalone").strip().lower()
    role = raw_role if raw_role in VALID_ROLES else "standalone"

    host_name = active_env.get("FACTORY_HOST_NAME", "").strip() or str(data.get("host_name") or "").strip()
    raw_master = active_env.get("FACTORY_MASTER", "").strip() or str(data.get("master") or "").strip()
    master = raw_master or None
    machines = _norm_str_tuple(data.get("machines"))
    allow_machines = _norm_str_tuple(data.get("allow_machines"))
    auto_discover = bool(data.get("auto_discover_hc", True))
    try:
        poll_timeout_s = max(1.0, float(data.get("poll_timeout_s", DEFAULT_POLL_TIMEOUT_S)))
    except (TypeError, ValueError):
        poll_timeout_s = DEFAULT_POLL_TIMEOUT_S

    return FleetConfig(
        role=role,
        host_name=host_name,
        master=master,
        machines=machines,
        allow_machines=allow_machines,
        auto_discover_hc=auto_discover,
        poll_timeout_s=poll_timeout_s,
    )


def save_fleet_config(cfg: FleetConfig, config_path: Path | None = None) -> Path:
    """Atomically write `fleet.json`."""
    path = Path(config_path).expanduser() if config_path is not None else default_fleet_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def discover_hc_machines(
    *,
    cfg: FleetConfig | None = None,
    hc_binary: str = "hc",
    run_fn: Callable[[list[str], float | None], Any] | None = None,
) -> list[FleetMachine]:
    """Discover configured remote machines via `hc machine ls --json` filtered by `cfg`."""
    active_cfg = cfg or FleetConfig()
    discovered: dict[str, FleetMachine] = {}

    if active_cfg.auto_discover_hc or active_cfg.machines:
        try:
            if run_fn is not None:
                raw = run_fn([hc_binary, "machine", "ls", "--json"], 5.0)
            else:
                raw = run_cli([hc_binary, "machine", "ls", "--json"], timeout=5.0, parse_json=True)
        except (HerdrError, OSError):
            raw = {}

        items = raw.get("machines") if isinstance(raw, dict) else None
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                if entry.get("temporary"):
                    continue
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                discovered[name] = FleetMachine(
                    name=name,
                    state=str(entry.get("state") or "unknown"),
                    target=str(entry.get("target") or ""),
                    via=bool(entry.get("via", False)),
                    temporary=False,
                    keeps_running_after_logout=entry.get("keeps_running_after_logout"),
                    why=str(entry.get("why") or ""),
                )

    result: list[FleetMachine] = []
    allow_set = set(active_cfg.allow_machines)
    explicit_set = set(active_cfg.machines)

    if active_cfg.auto_discover_hc:
        for name in sorted(discovered):
            if allow_set and name not in allow_set:
                continue
            result.append(discovered[name])

    for name in active_cfg.machines:
        if allow_set and name not in allow_set:
            continue
        if any(m.name == name for m in result):
            continue
        if name in discovered:
            result.append(discovered[name])
        else:
            result.append(FleetMachine(name=name, state="unconfigured", why="not added in hc machine ls"))

    if not active_cfg.auto_discover_hc and not explicit_set:
        return []
    return result


def build_remote_exec_argv(
    machine: str,
    factory_argv: Sequence[str],
    *,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = 60.0,
    cwd: str | None = None,
) -> list[str]:
    """Build the `hc exec --on <machine> ...` argv, ensuring `$HOME/.local/bin` is on remote PATH."""
    clamped_timeout = max(1, min(600, int(round(timeout_s))))
    cmd = [
        hc_binary,
        "exec",
        "--on",
        machine,
        "--timeout",
        str(clamped_timeout),
        "--env",
        "FACTORY_HERDR_BACKEND=app",
        "--env",
        "FACTORY_HERDR_ATTACH=1",
    ]
    if cwd:
        cmd.extend(["--cwd", cwd])
    cmd.extend(
        [
            "--",
            "sh",
            "-c",
            f'PATH="$HOME/.local/bin:$HOME/.gemini/antigravity-cli/bin:$PATH"; export PATH; exec {remote_factory_bin} "$@"',
            "_",
            *factory_argv,
        ]
    )
    return cmd


def run_remote_factory_ctl(
    machine: str,
    factory_argv: Sequence[str],
    *,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = 60.0,
    cwd: str | None = None,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Proxy a `factory-ctl` invocation onto `machine` via `hc exec --on <machine>`."""
    argv = build_remote_exec_argv(
        machine,
        factory_argv,
        hc_binary=hc_binary,
        remote_factory_bin=remote_factory_bin,
        timeout_s=timeout_s,
        cwd=cwd,
    )
    return subprocess.run(
        argv,
        capture_output=capture_output,
        text=True,
        timeout=max(5.0, float(timeout_s) + 5.0),
        check=False,
    )


def run_remote_factory_json(
    machine: str,
    factory_argv: Sequence[str],
    *,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
) -> dict[str, Any]:
    """Run a JSON-returning `factory-ctl` command on `machine` and parse its stdout."""
    proc = run_remote_factory_ctl(
        machine,
        factory_argv,
        hc_binary=hc_binary,
        remote_factory_bin=remote_factory_bin,
        timeout_s=timeout_s,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        raise HerdrError(
            f"remote factory-ctl on {machine} failed ({proc.returncode}): {detail}",
            returncode=proc.returncode,
            stderr=proc.stderr or "",
        )
    raw = (proc.stdout or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HerdrError(f"malformed JSON from {machine}: {raw[:200]}", returncode=1) from exc
    if not isinstance(parsed, dict):
        return {"value": parsed}
    return parsed


def qualify_machine_key(machine: str, item_id: str) -> str:
    """Prefix `item_id` with `<machine>:` when `machine` is non-empty and not already prefixed."""
    if not machine:
        return item_id
    prefix = f"{machine}:"
    return item_id if item_id.startswith(prefix) else f"{prefix}{item_id}"


def split_machine_key(value: str) -> tuple[str, str]:
    """Split `<machine>:<item_id>` when present; otherwise return `('', value)`."""
    if ":" in value:
        head, tail = value.split(":", 1)
        if head and tail:
            return (head, tail)
    return ("", value)


def _lane_from_dict(raw: Mapping[str, Any], *, machine: str) -> LaneRecord:
    raw_id = str(raw.get("lane_id") or "")
    q_id = qualify_machine_key(machine, raw_id)
    orch = raw.get("orch_pane")
    brain = raw.get("brain_pane")
    build = raw.get("build_pane")
    return LaneRecord(
        lane_id=q_id,
        issue_id=str(raw.get("issue_id") or ""),
        repo_root=str(raw.get("repo_root") or ""),
        repo_name=str(raw.get("repo_name") or ""),
        worktree_path=str(raw.get("worktree_path") or ""),
        branch=str(raw.get("branch") or ""),
        base_branch=str(raw.get("base_branch") or "main"),
        base_sha=str(raw.get("base_sha") or ""),
        delivery_mode=str(raw.get("delivery_mode") or "deliver"),
        delivery_style=str(raw.get("delivery_style") or "direct_squash"),
        lane_count=int(raw.get("lane_count") or 2),
        builder_model=str(raw.get("builder_model") or ""),
        workspace_id=qualify_machine_key(machine, str(raw["workspace_id"])) if raw.get("workspace_id") else None,
        orch_pane=qualify_machine_key(machine, str(orch)) if orch else None,
        brain_pane=qualify_machine_key(machine, str(brain)) if brain else None,
        build_pane=qualify_machine_key(machine, str(build)) if build else None,
        pi_run_id=str(raw["pi_run_id"]) if raw.get("pi_run_id") else None,
        stage=str(raw.get("stage") or ""),
        status=str(raw.get("status") or ""),
        repair_rounds=int(raw.get("repair_rounds") or 0),
        finding_counts=dict(raw.get("finding_counts") or {}),
        ceo_wakes=int(raw.get("ceo_wakes") or 0),
        human_escalations=int(raw.get("human_escalations") or 0),
        jev_overrides=int(raw.get("jev_overrides") or 0),
        first_pass_accept=raw.get("first_pass_accept"),
        last_candidate_sha=raw.get("last_candidate_sha"),
        last_ceo_wake_key=raw.get("last_ceo_wake_key"),
        blocker_summary=raw.get("blocker_summary"),
        created_at=float(raw.get("created_at") or 0.0),
        updated_at=float(raw.get("updated_at") or 0.0),
        completed_at=float(raw["completed_at"]) if raw.get("completed_at") is not None else None,
        pipeline_version=raw.get("pipeline_version"),
        pipeline_meta=dict(raw.get("pipeline_meta") or {}),
        failure_category=raw.get("failure_category"),
        experiments=dict(raw.get("experiments") or {}),
        prompt_variant=raw.get("prompt_variant"),
        machine=machine,
    )


def _release_from_dict(raw: Mapping[str, Any], *, machine: str) -> ReleaseRecord:
    raw_id = str(raw.get("release_id") or "")
    raw_lane = raw.get("lane_id")
    return ReleaseRecord(
        release_id=qualify_machine_key(machine, raw_id),
        lane_id=qualify_machine_key(machine, str(raw_lane)) if raw_lane else None,
        issue_id=str(raw["issue_id"]) if raw.get("issue_id") else None,
        repo_root=str(raw.get("repo_root") or ""),
        repo_name=str(raw.get("repo_name") or ""),
        repo_slug=raw.get("repo_slug"),
        base_branch=str(raw.get("base_branch") or "main"),
        commit_sha=str(raw.get("commit_sha") or ""),
        pr_number=raw.get("pr_number"),
        pr_url=raw.get("pr_url"),
        tag=raw.get("tag"),
        status=str(raw.get("status") or ""),
        ci_state=str(raw.get("ci_state") or "pending"),
        ci_checks=dict(raw.get("ci_checks") or {}),
        failed_checks=list(raw.get("failed_checks") or []),
        risk_flags=list(raw.get("risk_flags") or []),
        stages=list(raw.get("stages") or []),
        current_stage_idx=int(raw.get("current_stage_idx") or 0),
        deploy_mode=str(raw.get("deploy_mode") or "none"),
        deploy_pid=raw.get("deploy_pid"),
        deploy_log_path=raw.get("deploy_log_path"),
        kube_pr_number=raw.get("kube_pr_number"),
        kube_pr_url=raw.get("kube_pr_url"),
        kube_merge_sha=raw.get("kube_merge_sha"),
        previous_pins=dict(raw.get("previous_pins") or {}),
        rollback_cmd=raw.get("rollback_cmd"),
        rollout_detail=raw.get("rollout_detail"),
        last_notified_key=raw.get("last_notified_key"),
        error_summary=raw.get("error_summary"),
        created_at=float(raw.get("created_at") or 0.0),
        updated_at=float(raw.get("updated_at") or 0.0),
        completed_at=float(raw["completed_at"]) if raw.get("completed_at") is not None else None,
        machine=machine,
    )


def _alert_from_dict(raw: Mapping[str, Any], *, machine: str) -> AlertRecord:
    raw_id = str(raw.get("alert_id") or "")
    raw_lane = raw.get("lane_id")
    raw_title = str(raw.get("title") or "")
    title = raw_title if (not machine or raw_title.startswith(f"[{machine}]")) else f"[{machine}] {raw_title}"
    return AlertRecord(
        alert_id=qualify_machine_key(machine, raw_id),
        lane_id=qualify_machine_key(machine, str(raw_lane)) if raw_lane else None,
        source=str(raw.get("source") or "remote"),
        title=title,
        body=raw.get("body"),
        sound=raw.get("sound"),
        status=str(raw.get("status") or "open"),
        created_at=float(raw.get("created_at") or 0.0),
        updated_at=float(raw.get("updated_at") or 0.0),
        resolved_at=float(raw["resolved_at"]) if raw.get("resolved_at") is not None else None,
        resolved_by=raw.get("resolved_by"),
        machine=machine,
    )


def _event_from_dict(raw: Mapping[str, Any], *, machine: str) -> EventRecord:
    raw_lane = raw.get("lane_id")
    return EventRecord(
        id=int(raw.get("id") or 0),
        lane_id=qualify_machine_key(machine, str(raw_lane)) if raw_lane else None,
        kind=str(raw.get("kind") or ""),
        payload=dict(raw.get("payload") or {}),
        created_at=float(raw.get("created_at") or 0.0),
        machine=machine,
    )


def _bead_from_dict(raw: Mapping[str, Any], *, machine: str) -> BeadIssue:
    repo = str(raw.get("repo") or "")
    repo_path = str(raw.get("repo_path") or "")
    q_repo_path = qualify_machine_key(machine, repo_path) if (machine and repo_path) else repo_path
    return BeadIssue(
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or ""),
        status=str(raw.get("status") or ""),
        priority=int(raw.get("priority") if raw.get("priority") is not None else 2),
        updated_at=str(raw.get("updated_at") or ""),
        created_at=str(raw.get("created_at") or ""),
        description=str(raw.get("description") or ""),
        issue_type=str(raw.get("issue_type") or "task"),
        assignee=str(raw.get("assignee") or ""),
        repo=f"{machine}/{repo}" if (machine and repo) else repo,
        repo_path=q_repo_path,
        machine=machine,
    )


def _progress_from_dict(raw: Mapping[str, Any]) -> ProgressSnapshot:
    raw_items = raw.get("items")
    items: tuple[dict[str, Any], ...] = (
        tuple(dict(item) for item in raw_items if isinstance(item, Mapping))
        if isinstance(raw_items, (list, tuple))
        else ()
    )
    ttl_val = raw.get("heartbeat_ttl_s")
    if ttl_val is None:
        ttl_val = raw.get("heartbeat_ttl_seconds")
    completed_val = raw.get("completed")
    if completed_val is None:
        completed_val = raw.get("step")
    return ProgressSnapshot(
        source=str(raw.get("source") or "remote"),
        kind=str(raw.get("kind") or "generic"),
        updated_at=float(raw.get("updated_at") or 0.0),
        heartbeat_ttl_s=float(ttl_val) if ttl_val is not None else 360.0,
        phase=str(raw.get("phase") or ""),
        current_wave=str(raw.get("current_wave") or ""),
        current_target=str(raw.get("current_target") or raw.get("current_item") or ""),
        completed=int(completed_val) if completed_val is not None else 0,
        total=int(raw["total"]) if raw.get("total") is not None else None,
        failed=int(raw.get("failed") or 0),
        detail=str(raw.get("detail") or ""),
        log_path=str(raw["log_path"]) if raw.get("log_path") else None,
        items=items,
        status=str(raw.get("status") or raw.get("state") or "running"),
    )


def build_local_snapshot(
    ledger: FactoryLedger,
    *,
    cfg: FleetConfig | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    pending_ceo_packets: Sequence[Mapping[str, Any]] = (),
    include_beads: bool = True,
    beads_repos: Sequence[Path] | None = None,
    auto_spawn_label: str = "auto-factory",
    labeled_reader: Callable[[str | Path, str], list[BeadIssue]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Serialize this machine's Factory state into a compact JSON snapshot for Master HQ."""
    active_cfg = cfg or load_fleet_config()
    ref_now = time.time() if now is None else float(now)
    lanes = ledger.list_lanes(active_only=False)
    releases = ledger.list_releases(active_only=False)
    open_alerts = ledger.list_alerts(open_only=True)
    recent_events = ledger.list_events(since=ref_now - 7 * 86400)[-40:]
    wiki_lock = ledger.lock_status("wiki")

    progress_out: dict[str, dict[str, Any]] = {}
    for ln in lanes:
        if ln.status not in ("DONE", "CLEANED", "CANCELLED"):
            try:
                snap = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
                if snap is not None:
                    progress_out[ln.lane_id] = asdict(snap)
            except Exception:
                pass

    beads_payload: dict[str, Any] = {
        "repos_scanned": 0,
        "repos_with_beads": 0,
        "repo_paths": [],
        "issues": [],
        "status_counts": {},
        "errors": {},
        "labeled_issues": {},
    }
    if include_beads:
        if beads_repos is None:
            extra_repos = [ln.repo_root for ln in lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED") and ln.repo_root]
            repos = discover_local_bead_repos(extra_repos=extra_repos)
        else:
            repos = list(beads_repos)
        snap = collect_local_beads(repos)
        reader = labeled_reader or list_labeled_ready_beads
        labeled_map: dict[str, list[str]] = {}
        lbl = str(auto_spawn_label or "").strip()
        if lbl:
            for rpath in snap.get("repo_paths") or []:
                found = reader(str(rpath), lbl)
                if found:
                    labeled_map[str(rpath)] = sorted({b.id for b in found if b.id})
        beads_payload = {
            "repos_scanned": snap.get("repos_scanned", 0),
            "repos_with_beads": snap.get("repos_with_beads", 0),
            "repo_paths": list(snap.get("repo_paths") or []),
            "status_counts": dict(snap.get("status_counts") or {}),
            "errors": dict(snap.get("errors") or {}),
            "issues": [asdict(issue) for issue in (snap.get("issues") or [])],
            "labeled_issues": {lbl: labeled_map} if (lbl and labeled_map) else {},
        }

    return {
        "version": 1,
        "host": active_cfg.resolved_host_name(),
        "role": active_cfg.role,
        "ts": ref_now,
        "lanes": [ln.to_dict() for ln in lanes],
        "releases": [rel.to_dict() for rel in releases],
        "open_alerts": [a.to_dict() for a in open_alerts],
        "recent_events": [ev.to_dict() for ev in recent_events],
        "wiki_lock": wiki_lock,
        "agent_statuses": dict(agent_statuses or {}),
        "progress": progress_out,
        "pending_ceo_packets": [dict(p) for p in pending_ceo_packets],
        "beads_snapshot": beads_payload,
    }


def deserialize_remote_snapshot(machine: str, payload: Mapping[str, Any], *, state: str = "connected") -> RemoteHostSnapshot:
    """Convert raw remote `fleet snapshot --json` JSON into typed records tagged with `machine`."""
    lanes = [
        _lane_from_dict(item, machine=machine)
        for item in (payload.get("lanes") or [])
        if isinstance(item, Mapping)
    ]
    releases = [
        _release_from_dict(item, machine=machine)
        for item in (payload.get("releases") or [])
        if isinstance(item, Mapping)
    ]
    open_alerts = [
        _alert_from_dict(item, machine=machine)
        for item in (payload.get("open_alerts") or [])
        if isinstance(item, Mapping)
    ]
    recent_events = [
        _event_from_dict(item, machine=machine)
        for item in (payload.get("recent_events") or [])
        if isinstance(item, Mapping)
    ]

    raw_statuses = payload.get("agent_statuses") or {}
    agent_statuses: dict[str, str] = {}
    if isinstance(raw_statuses, Mapping):
        for k, v in raw_statuses.items():
            if k and v:
                agent_statuses[qualify_machine_key(machine, str(k))] = str(v)

    raw_progress = payload.get("progress") or {}
    progress: dict[str, ProgressSnapshot] = {}
    if isinstance(raw_progress, Mapping):
        for lid, p_raw in raw_progress.items():
            if lid and isinstance(p_raw, Mapping):
                progress[qualify_machine_key(machine, str(lid))] = _progress_from_dict(p_raw)

    raw_beads = payload.get("beads_snapshot") or {}
    issues = [
        _bead_from_dict(item, machine=machine)
        for item in (raw_beads.get("issues") or [])
        if isinstance(item, Mapping)
    ]
    errors_map: dict[str, str] = {}
    for k, v in (raw_beads.get("errors") or {}).items():
        errors_map[f"{machine}:{k}"] = str(v)
    labeled_issues_out: dict[str, dict[str, list[str]]] = {}
    raw_labeled = raw_beads.get("labeled_issues") or {}
    if isinstance(raw_labeled, Mapping):
        for lbl_name, repo_map in raw_labeled.items():
            if not lbl_name or not isinstance(repo_map, Mapping):
                continue
            qual_map: dict[str, list[str]] = {}
            for rpath, id_list in repo_map.items():
                if not rpath or not isinstance(id_list, (list, tuple)):
                    continue
                cleaned_ids = [str(i).strip() for i in id_list if str(i or "").strip()]
                if cleaned_ids:
                    qual_map[qualify_machine_key(machine, str(rpath))] = cleaned_ids
            if qual_map:
                labeled_issues_out[str(lbl_name)] = qual_map
    beads_snapshot = {
        "repos_scanned": int(raw_beads.get("repos_scanned") or 0),
        "repos_with_beads": int(raw_beads.get("repos_with_beads") or 0),
        "repo_paths": [qualify_machine_key(machine, str(p)) for p in (raw_beads.get("repo_paths") or [])],
        "status_counts": dict(raw_beads.get("status_counts") or {}),
        "errors": errors_map,
        "issues": issues,
        "labeled_issues": labeled_issues_out,
    }

    packets: list[dict[str, Any]] = []
    for pkt in payload.get("pending_ceo_packets") or []:
        if isinstance(pkt, Mapping):
            copy_pkt = dict(pkt)
            copy_pkt.setdefault("machine", machine)
            packets.append(copy_pkt)

    return RemoteHostSnapshot(
        machine=machine,
        state=state,
        ok=True,
        role=str(payload.get("role") or "worker"),
        host_name=str(payload.get("host") or machine),
        ts=float(payload.get("ts") or time.time()),
        lanes=lanes,
        releases=releases,
        open_alerts=open_alerts,
        recent_events=recent_events,
        beads_snapshot=beads_snapshot,
        agent_statuses=agent_statuses,
        progress=progress,
        pending_ceo_packets=packets,
        wiki_lock=payload.get("wiki_lock") if isinstance(payload.get("wiki_lock"), dict) else None,
    )


def collect_fleet_snapshots(
    cfg: FleetConfig,
    *,
    include_beads: bool = True,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    machines_override: Sequence[FleetMachine] | None = None,
    fetch_fn: Callable[[str, Sequence[str], float], dict[str, Any]] | None = None,
    max_workers: int = 4,
) -> list[RemoteHostSnapshot]:
    """Poll all connected remote machines in parallel, degrading gracefully on offline hosts."""
    machines = (
        list(machines_override)
        if machines_override is not None
        else discover_hc_machines(cfg=cfg, hc_binary=hc_binary)
    )
    if not machines:
        return []

    snapshot_argv = ["fleet", "snapshot", "--json"]
    if not include_beads:
        snapshot_argv.append("--no-beads")

    def _poll_one(m: FleetMachine) -> RemoteHostSnapshot:
        if not m.connected:
            return RemoteHostSnapshot(
                machine=m.name,
                state=m.state,
                ok=False,
                error=m.why or m.state,
            )
        try:
            if fetch_fn is not None:
                payload = fetch_fn(m.name, snapshot_argv, cfg.poll_timeout_s)
            else:
                payload = run_remote_factory_json(
                    m.name,
                    snapshot_argv,
                    hc_binary=hc_binary,
                    remote_factory_bin=remote_factory_bin,
                    timeout_s=cfg.poll_timeout_s,
                )
            return deserialize_remote_snapshot(m.name, payload, state=m.state)
        except Exception as exc:
            return RemoteHostSnapshot(
                machine=m.name,
                state=m.state,
                ok=False,
                error=str(exc),
            )

    if len(machines) == 1:
        return [_poll_one(machines[0])]

    with ThreadPoolExecutor(max_workers=min(max_workers, len(machines))) as pool:
        return list(pool.map(_poll_one, machines))


def merge_beads_snapshots(
    local_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot],
) -> dict[str, Any]:
    """Merge local and remote beads snapshots for Master HQ TUI."""
    repos_scanned = int(local_snapshot.get("repos_scanned") or 0)
    repos_with_beads = int(local_snapshot.get("repos_with_beads") or 0)
    repo_paths = list(local_snapshot.get("repo_paths") or [])
    issues: list[BeadIssue] = list(local_snapshot.get("issues") or [])
    status_counts: dict[str, int] = dict(local_snapshot.get("status_counts") or {})
    errors: dict[str, str] = dict(local_snapshot.get("errors") or {})

    for snap in remote_snapshots:
        if not snap.ok:
            continue
        rb = snap.beads_snapshot or {}
        repos_scanned += int(rb.get("repos_scanned") or 0)
        repos_with_beads += int(rb.get("repos_with_beads") or 0)
        repo_paths.extend(rb.get("repo_paths") or [])
        issues.extend(rb.get("issues") or [])
        for k, v in (rb.get("status_counts") or {}).items():
            status_counts[k] = status_counts.get(k, 0) + int(v or 0)
        for k, v in (rb.get("errors") or {}).items():
            errors[k] = str(v)

    issues.sort(key=lambda issue: (*issue.sort_key(), issue.repo))
    return {
        "repos_scanned": repos_scanned,
        "repos_with_beads": repos_with_beads,
        "repo_paths": repo_paths,
        "issues": issues,
        "status_counts": status_counts,
        "errors": errors,
    }


def fetch_remote_bead_detail(
    machine: str,
    repo_path: str,
    issue_id: str,
    *,
    hc_binary: str = "hc",
    timeout_s: float = 10.0,
) -> tuple[BeadDetail | None, str | None]:
    """Fetch full `bd show` detail from a remote machine via `hc exec --on <machine>`."""
    try:
        proc = subprocess.run(
            [
                hc_binary,
                "exec",
                "--on",
                machine,
                "--cwd",
                repo_path,
                "--timeout",
                str(max(1, int(timeout_s))),
                "--",
                "bd",
                "show",
                issue_id,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s + 5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (None, str(exc))
    if proc.returncode != 0:
        return (None, (proc.stderr or proc.stdout or f"bd show exited {proc.returncode}").strip())
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return (None, "malformed JSON from remote bd show")
    raw = parsed[0] if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) else (parsed if isinstance(parsed, dict) else None)
    if raw is None:
        return (None, "empty response from remote bd show")
    repo_name = Path(repo_path).name or repo_path
    return (
        BeadDetail(
            id=str(raw.get("id") or issue_id),
            title=str(raw.get("title") or ""),
            status=str(raw.get("status") or ""),
            priority=int(raw.get("priority") if raw.get("priority") is not None else 2),
            issue_type=str(raw.get("issue_type") or "task"),
            owner=str(raw.get("owner") or ""),
            assignee=str(raw.get("assignee") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            created_by=str(raw.get("created_by") or ""),
            description=str(raw.get("description") or ""),
            notes=str(raw.get("notes") or ""),
            design=str(raw.get("design") or ""),
            acceptance_criteria=str(raw.get("acceptance_criteria") or ""),
            labels=tuple(str(x) for x in (raw.get("labels") or []) if x),
            repo=f"{machine}/{repo_name}",
            repo_path=qualify_machine_key(machine, repo_path),
        ),
        None,
    )


def relay_ceo_packet_to_master(
    master_machine: str,
    packet: Mapping[str, Any],
    *,
    host_name: str = "",
    hc_binary: str = "hc",
    run_fn: Callable[[list[str], float | None], Any] | None = None,
) -> tuple[bool, str]:
    """Relay a worker `FACTORY_EVENT` packet to the Master HQ CEO terminal via `hc send`."""
    enriched = dict(packet)
    enriched.setdefault("machine", host_name or socket.gethostname())
    prefix = f"{master_machine}/"

    def _call(argv: list[str], timeout: float = 10.0) -> Any:
        if run_fn is not None:
            return run_fn(argv, timeout)
        return run_cli(argv, timeout=timeout, parse_json=True)

    target_addr: str | None = None
    try:
        ls_res = _call([hc_binary, "ls", "--json"], 5.0)
        terminals = ls_res.get("terminals") if isinstance(ls_res, dict) else None
        if isinstance(terminals, list):
            for term in terminals:
                if not isinstance(term, dict):
                    continue
                addr = str(term.get("address") or "")
                if not addr.startswith(prefix):
                    continue
                labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
                name = str(labels.get("factory.agent") or term.get("name") or "").strip().lower()
                if name == "ceo":
                    target_addr = addr
                    break
    except Exception as exc:
        return (False, f"master ceo discovery failed: {exc}")

    if not target_addr:
        return (False, f"no live ceo terminal found on master {master_machine!r}")

    msg = f"FACTORY_EVENT {json.dumps(enriched, ensure_ascii=False, sort_keys=True)}"
    try:
        _call([hc_binary, "send", "--json", target_addr, msg], 15.0)
        return (True, target_addr)
    except Exception as exc:
        return (False, f"hc send to {target_addr} failed: {exc}")


def list_fleet_agents(
    *,
    hc_binary: str = "hc",
    include_shells: bool = False,
    run_fn: Callable[[list[str], float | None], Any] | None = None,
) -> list[dict[str, Any]]:
    """List live agents (and optionally all terminals) across local and connected `hc` machines."""
    try:
        if run_fn is not None:
            raw = run_fn([hc_binary, "ls", "--json"], 5.0)
        else:
            raw = run_cli([hc_binary, "ls", "--json"], timeout=5.0, parse_json=True)
    except (HerdrError, OSError):
        return []

    terminals = raw.get("terminals") if isinstance(raw, dict) else None
    if not isinstance(terminals, list):
        return []

    out: list[dict[str, Any]] = []
    for item in terminals:
        if not isinstance(item, dict):
            continue
        addr = str(item.get("address") or "").strip()
        if not addr:
            continue
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        role = str(labels.get("factory.agent") or "").strip()
        kind = str(labels.get("factory.kind") or item.get("agent") or "").strip()
        raw_status = item.get("status")
        status = (
            str(raw_status.get("state") or "")
            if isinstance(raw_status, dict)
            else (str(raw_status) if raw_status else "")
        )
        name = role or str(item.get("name") or "").strip()
        if not include_shells and not (role or kind or status):
            continue
        if "/" in addr:
            machine, local_addr = addr.split("/", 1)
        else:
            machine, local_addr = ("local", addr)
        out.append(
            {
                "address": addr,
                "local_address": local_addr,
                "machine": machine,
                "name": name or local_addr,
                "role": role,
                "kind": kind or "shell",
                "status": status or str(item.get("state") or "live"),
                "space": str(labels.get("herdr.space") or ""),
                "cwd": str(item.get("cwd") or ""),
            }
        )
    out.sort(key=lambda a: ("" if a["machine"] == "local" else a["machine"], a["name"], a["address"]))
    return out


def format_fleet_agents_text(agents: Sequence[Mapping[str, Any]]) -> str:
    """Render a compact table of addressable agents across local and connected nodes."""
    if not agents:
        return "(no live agents found)"
    rows = [
        f"MACHINE          ADDRESS              NAME                   KIND        STATUS     CWD",
        f"{'-' * 98}",
    ]
    for ag in agents:
        rows.append(
            f"{str(ag.get('machine') or 'local')[:16]:<16} "
            f"{str(ag.get('address') or '')[:20]:<20} "
            f"{str(ag.get('name') or '')[:22]:<22} "
            f"{str(ag.get('kind') or '')[:11]:<11} "
            f"{str(ag.get('status') or '')[:10]:<10} "
            f"{str(ag.get('cwd') or '')[:32]}"
        )
    return "\n".join(rows)


def format_fleet_status_text(
    local_host: str,
    local_role: str,
    local_lanes: Sequence[LaneRecord],
    local_alerts: Sequence[AlertRecord],
    remote_snapshots: Sequence[RemoteHostSnapshot],
) -> str:
    """Render a compact table summarizing local + remote fleet hosts."""
    local_active = sum(1 for ln in local_lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED"))
    local_blocked = sum(1 for ln in local_lanes if ln.status in ("BLOCKED", "NEEDS_CEO", "ESCALATED"))
    rows = [
        f"HOST                 ROLE        STATE        ACTIVE  BLOCKED  ALERTS  DETAIL",
        f"{'-' * 82}",
        f"{local_host[:20]:<20} {local_role:<11} {'local':<12} {local_active:<7} {local_blocked:<8} {len(local_alerts):<7} (this host)",
    ]
    for snap in remote_snapshots:
        s = snap.summary_dict()
        state_str = s["state"] if s["ok"] else f"{s['state']}!"
        detail = s["error"] if not s["ok"] else f"{s['open_beads']} beads, {s['active_releases']} rel"
        rows.append(
            f"{snap.machine[:20]:<20} {s['role']:<11} {state_str:<12} {s['active_lanes']:<7} {s['blocked_lanes']:<8} {s['open_alerts']:<7} {detail}"
        )
    return "\n".join(rows)
