"""Federated Master HQ and multi-machine fleet coordination over `herdr-core` (`hc`)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qsl, urlsplit

from .beads import (
    BeadDetail,
    BeadIssue,
    EXCLUDED_STATUSES,
    _ensure_beads_dir_mode,
    _fresher_timestamp,
    canonical_repo_name,
    choose_authoritative_record,
    collect_labeled_ready_beads,
    collect_local_beads,
    discover_local_bead_repos,
    inspect_embeddeddolt_layout,
    list_labeled_ready_beads,
    parse_iso_timestamp,
    summarize_bd_error,
    sync_local_beads_repos,
)
from .herdr_backends import HerdrError, run_cli
from .ledger import (
    AgentTaskRecord,
    AgyStartupErrorRecord,
    AlertRecord,
    EventRecord,
    FactoryLedger,
    LaneRecord,
    PermissionRequestRecord,
    ReleaseRecord,
    SkillAttemptTotalRecord,
    SkillEvaluationRecord,
    SkillObservationRecord,
    TokenUsageRecord,
    compute_agent_task_stats,
)
from .progress import ProgressSnapshot, resolve_lane_progress
from .repo_init_alerts import scrub_repo_init_secrets
from .wiki_hub import encode_delta_b64

DEFAULT_FLEET_CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "fleet.json"
VALID_ROLES: frozenset[str] = frozenset({"standalone", "master", "worker"})
DEFAULT_POLL_TIMEOUT_S = 10.0
DEFAULT_MAX_LANES = 4


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _parse_bool(raw: Any, *, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    return default


def resolve_hc_binary(hc_binary: str = "hc") -> str:
    candidate = (hc_binary or "").strip() or "hc"
    if os.path.sep in candidate or (os.altsep and os.altsep in candidate):
        return hc_binary
    if shutil.which(candidate) is not None:
        return hc_binary
    for directory in (Path.home() / ".local" / "bin", Path("/usr/local/bin")):
        probe = directory / candidate
        if probe.is_file() and os.access(probe, os.X_OK):
            return str(probe)
    return hc_binary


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
    max_lanes: int | None = None
    max_held_lanes: int | None = None

    def resolved_host_name(self) -> str:
        return self.host_name.strip() or socket.gethostname()

    def resolved_max_lanes(self) -> int:
        parsed = _parse_positive_int(self.max_lanes)
        return parsed if parsed is not None else DEFAULT_MAX_LANES

    def resolved_max_held_lanes(self, *, max_lanes: int | None = None) -> int | None:
        if self.max_held_lanes is not None:
            try:
                val = int(self.max_held_lanes)
            except (TypeError, ValueError):
                val = 0
            return None if val <= 0 else val
        eff_max = max_lanes if (max_lanes is not None and max_lanes > 0) else self.resolved_max_lanes()
        return max(2, int(eff_max))

    def is_master(self) -> bool:
        return self.role == "master"

    def is_worker(self) -> bool:
        return self.role == "worker"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role,
            "host_name": self.resolved_host_name(),
            "master": self.master,
            "machines": list(self.machines),
            "allow_machines": list(self.allow_machines),
            "auto_discover_hc": self.auto_discover_hc,
            "poll_timeout_s": self.poll_timeout_s,
        }
        parsed_max = _parse_positive_int(self.max_lanes)
        if parsed_max is not None:
            payload["max_lanes"] = parsed_max
        if self.max_held_lanes is not None:
            try:
                payload["max_held_lanes"] = max(0, int(self.max_held_lanes))
            except (TypeError, ValueError):
                pass
        return payload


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
    pending_wiki_deltas: list[dict[str, Any]] = field(default_factory=list)
    wiki_queue: dict[str, Any] = field(default_factory=dict)
    watch_running: bool | None = None
    max_lanes: int | None = None
    max_held_lanes: int | None = None
    token_usage: list[TokenUsageRecord] = field(default_factory=list)
    agent_tasks: list[AgentTaskRecord] = field(default_factory=list)
    skill_observations: list[SkillObservationRecord] = field(default_factory=list)
    skill_attempt_totals: list[SkillAttemptTotalRecord] = field(default_factory=list)
    skill_evaluations: list[SkillEvaluationRecord] = field(default_factory=list)
    permission_requests: list[PermissionRequestRecord] = field(default_factory=list)
    agy_startup_errors: list[AgyStartupErrorRecord] = field(default_factory=list)
    review_verdicts: list[dict[str, Any]] = field(default_factory=list)
    agy_version: str = ""
    dotfiles_sha: str = ""
    host_resources: dict[str, Any] = field(default_factory=dict)

    def summary_dict(self) -> dict[str, Any]:
        active_lanes = sum(1 for ln in self.lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED", "HELD"))
        held_lanes = sum(1 for ln in self.lanes if ln.status == "HELD")
        blocked_lanes = sum(
            1
            for ln in self.lanes
            if ln.status in ("BLOCKED", "NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE", "AWAIT_INTAKE", "WAIT_WIKI_LOCK", "ESCALATED")
        )
        open_beads = len(self.beads_snapshot.get("issues") or [])
        active_releases = sum(1 for r in self.releases if r.status not in ("ci_green", "deployed", "skipped"))
        tokens_total = sum(
            int(r.input_tokens) + int(r.cache_read_tokens) + int(r.cache_write_tokens) + int(r.output_tokens)
            for r in self.token_usage
            if r.status == "observed"
        )
        return {
            "machine": self.machine,
            "host_name": self.host_name or self.machine,
            "role": self.role,
            "state": self.state,
            "ok": self.ok,
            "error": self.error,
            "active_lanes": active_lanes,
            "held_lanes": held_lanes,
            "max_lanes": self.max_lanes,
            "max_held_lanes": self.max_held_lanes,
            "total_lanes": len(self.lanes),
            "blocked_lanes": blocked_lanes,
            "open_alerts": len(self.open_alerts),
            "open_beads": open_beads,
            "active_releases": active_releases,
            "pending_ceo_packets": len(self.pending_ceo_packets),
            "watch_running": self.watch_running,
            "tokens_total": tokens_total,
            "agent_tasks_total": len(self.agent_tasks),
            "agy_version": self.agy_version,
            "dotfiles_sha": self.dotfiles_sha,
            "agy_startup_errors": len(self.agy_startup_errors),
            "host_resources": dict(self.host_resources),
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
    auto_discover = _parse_bool(data.get("auto_discover_hc"), default=True)
    env_auto_discover = active_env.get("FACTORY_AUTO_DISCOVER_HC", "").strip()
    if env_auto_discover:
        auto_discover = _parse_bool(env_auto_discover, default=auto_discover)
    if role == "master" and not auto_discover and not machines and not env_auto_discover:
        auto_discover = True
    try:
        poll_timeout_s = max(1.0, float(data.get("poll_timeout_s", DEFAULT_POLL_TIMEOUT_S)))
    except (TypeError, ValueError):
        poll_timeout_s = DEFAULT_POLL_TIMEOUT_S
    max_lanes = _parse_positive_int(active_env.get("FACTORY_MAX_LANES"))
    if max_lanes is None:
        max_lanes = _parse_positive_int(data.get("max_lanes"))
    max_held_lanes: int | None = None
    raw_env_held = active_env.get("FACTORY_MAX_HELD_LANES")
    if raw_env_held is not None and str(raw_env_held).strip() != "":
        try:
            max_held_lanes = max(0, int(str(raw_env_held).strip()))
        except ValueError:
            max_held_lanes = None
    elif data.get("max_held_lanes") is not None and str(data.get("max_held_lanes")).strip() != "":
        try:
            max_held_lanes = max(0, int(data.get("max_held_lanes")))
        except (TypeError, ValueError):
            max_held_lanes = None

    return FleetConfig(
        role=role,
        host_name=host_name,
        master=master,
        machines=machines,
        allow_machines=allow_machines,
        auto_discover_hc=auto_discover,
        poll_timeout_s=poll_timeout_s,
        max_lanes=max_lanes,
        max_held_lanes=max_held_lanes,
    )


def resolve_max_held_lanes(
    explicit: int | None = None,
    *,
    fleet_config: FleetConfig | None = None,
    max_lanes: int | None = None,
    env: Mapping[str, str] | None = None,
) -> int | None:
    """Resolve effective local held-lane cap (0/negative disables cap; default max(2, max_lanes))."""
    if explicit is not None:
        val = int(explicit)
        return None if val <= 0 else val
    active_env = os.environ if env is None else env
    raw_env = active_env.get("FACTORY_MAX_HELD_LANES")
    if raw_env is not None and str(raw_env).strip() != "":
        try:
            val = int(str(raw_env).strip())
            return None if val <= 0 else val
        except ValueError:
            pass
    cfg = fleet_config if fleet_config is not None else load_fleet_config(env=active_env)
    return cfg.resolved_max_held_lanes(max_lanes=max_lanes)


def resolve_max_lanes(
    explicit: int | None = None,
    *,
    fleet_config: FleetConfig | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve effective local lane cap from CLI flag, `FACTORY_MAX_LANES`, `fleet.json`, or default."""
    if explicit is not None:
        parsed_explicit = _parse_positive_int(explicit)
        if parsed_explicit is None:
            raise ValueError(f"max_lanes must be >= 1, got {explicit!r}")
        return parsed_explicit
    active_env = os.environ if env is None else env
    env_max = _parse_positive_int(active_env.get("FACTORY_MAX_LANES"))
    if env_max is not None:
        return env_max
    cfg = fleet_config if fleet_config is not None else load_fleet_config(env=active_env)
    return cfg.resolved_max_lanes()


def resolve_fleet_max_lanes(
    local_max_lanes: int,
    fleet_snapshots: Sequence[RemoteHostSnapshot] = (),
    *,
    is_master: bool = False,
    local_active_lanes: int = 0,
) -> int:
    """Resolve total displayed lane capacity across Master HQ and connected reporting workers."""
    base = max(1, int(local_max_lanes))
    if not is_master:
        return base
    remote_cap = sum(
        int(snap.max_lanes)
        for snap in fleet_snapshots
        if snap.ok and snap.max_lanes is not None and snap.max_lanes > 0
    )
    if remote_cap <= 0:
        return base
    if local_active_lanes > 0:
        return base + remote_cap
    return remote_cap


def save_fleet_config(cfg: FleetConfig, config_path: Path | None = None) -> Path:
    """Atomically write `fleet.json`."""
    path = Path(config_path).expanduser() if config_path is not None else default_fleet_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def sync_master_fleet_config(
    cfg: FleetConfig,
    *,
    worker_machines: Sequence[str] = (),
    config_path: Path | None = None,
    create_if_missing: bool = False,
) -> tuple[FleetConfig, bool]:
    """Repair degenerate master config and additively persist verified worker machines."""
    if not cfg.is_master():
        return (cfg, False)
    path = Path(config_path).expanduser() if config_path is not None else default_fleet_config_path()
    had_file = path.is_file()
    if not had_file and not create_if_missing:
        return (cfg, False)

    raw_data: dict[str, Any] = {}
    if had_file:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_data = loaded
        except (OSError, ValueError):
            raw_data = {}
        disk_role = str(raw_data.get("role") or "").strip().lower()
        if disk_role != "master":
            return (cfg, False)

    base_disk = load_fleet_config(config_path=path, env={}) if had_file else cfg
    self_names = {n for n in (base_disk.resolved_host_name(), socket.gethostname()) if n}
    allow_set = set(base_disk.allow_machines)
    filtered_workers: list[str] = []
    for machine in worker_machines:
        name = str(machine or "").strip()
        if not name or name in self_names:
            continue
        if allow_set and name not in allow_set:
            continue
        if name not in filtered_workers:
            filtered_workers.append(name)

    merged_machines = tuple(dict.fromkeys([*base_disk.machines, *filtered_workers]))
    updated_disk = FleetConfig(
        role="master",
        host_name=base_disk.host_name,
        master=None,
        machines=merged_machines,
        allow_machines=base_disk.allow_machines,
        auto_discover_hc=base_disk.auto_discover_hc or (not merged_machines),
        poll_timeout_s=base_disk.poll_timeout_s,
        max_lanes=base_disk.max_lanes,
    )
    if had_file and updated_disk.to_dict() == raw_data:
        return (cfg, False)

    save_fleet_config(updated_disk, config_path=path)
    return (load_fleet_config(config_path=path), True)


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
                raw = run_cli([resolve_hc_binary(hc_binary), "machine", "ls", "--json"], timeout=5.0, parse_json=True)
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
        "--env",
        "FACTORY_REMOTE_EXEC=1",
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
        hc_binary=resolve_hc_binary(hc_binary),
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
        last_ceo_wake_at=float(raw["last_ceo_wake_at"]) if raw.get("last_ceo_wake_at") is not None else None,
        ceo_wake_retries=int(raw.get("ceo_wake_retries") or 0),
        ceo_wake_pending=int(raw.get("ceo_wake_pending") or 0),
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
        issue_id=str(raw.get("issue_id") or ""),
        repo=str(raw.get("repo") or ""),
        repo_path=str(raw.get("repo_path") or ""),
        dedupe_key=str(raw.get("dedupe_key") or ""),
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


def _token_usage_from_dict(raw: Mapping[str, Any], *, machine: str) -> TokenUsageRecord:
    raw_lane = str(raw.get("lane_id") or "")
    q_lane = qualify_machine_key(machine, raw_lane) if raw_lane else ""
    cost_raw = raw.get("cost_usd")
    return TokenUsageRecord(
        id=int(raw.get("id") or 0),
        lane_id=q_lane,
        scope=str(raw.get("scope") or "lane_agent"),
        runtime=str(raw.get("runtime") or "unknown"),
        role=str(raw.get("role") or "unknown"),
        model=str(raw.get("model") or "unknown"),
        session_id=str(raw.get("session_id") or ""),
        status=str(raw.get("status") or "unobserved"),
        input_tokens=int(raw.get("input_tokens") or 0),
        cache_read_tokens=int(raw.get("cache_read_tokens") or 0),
        cache_write_tokens=int(raw.get("cache_write_tokens") or 0),
        output_tokens=int(raw.get("output_tokens") or 0),
        reasoning_tokens=int(raw.get("reasoning_tokens") or 0),
        api_calls=int(raw.get("api_calls") or 0),
        cost_usd=float(cost_raw) if cost_raw is not None else None,
        source=str(raw.get("source") or "none"),
        recorded_at=float(raw.get("recorded_at") or 0.0),
        machine=machine,
    )


def _agent_task_from_dict(raw: Mapping[str, Any], *, machine: str) -> AgentTaskRecord:
    raw_lane = str(raw.get("lane_id") or "")
    q_lane = qualify_machine_key(machine, raw_lane) if raw_lane else ""
    raw_pane = raw.get("pane_id")
    q_pane = qualify_machine_key(machine, str(raw_pane)) if raw_pane else None
    raw_meta = raw.get("meta")
    return AgentTaskRecord(
        id=int(raw.get("id") or 0),
        lane_id=q_lane,
        role=str(raw.get("role") or "unknown"),
        stage=str(raw.get("stage") or ""),
        action=str(raw.get("action") or ""),
        attempt=int(raw.get("attempt") or 1),
        model=str(raw.get("model") or "unknown"),
        pane_id=q_pane,
        status=str(raw.get("status") or "completed"),
        outcome=str(raw["outcome"]) if raw.get("outcome") is not None else None,
        started_at=float(raw.get("started_at") or 0.0),
        ended_at=_opt_float(raw.get("ended_at")),
        meta=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        machine=str(raw.get("machine") or machine),
    )


def _opt_int(raw: Any) -> int | None:
    return int(raw) if raw is not None else None


def _opt_float(raw: Any) -> float | None:
    return float(raw) if raw is not None else None


def _skill_observation_from_dict(raw: Mapping[str, Any], *, machine: str) -> SkillObservationRecord:
    raw_attempt = str(raw.get("attempt_id") or "")
    raw_task = str(raw.get("task_hash") or "")
    raw_run = str(raw.get("run_id") or "")
    return SkillObservationRecord(
        id=int(raw.get("id") or 0),
        task_hash=qualify_machine_key(machine, raw_task) if raw_task else "",
        run_id=qualify_machine_key(machine, raw_run) if raw_run else "",
        attempt_id=qualify_machine_key(machine, raw_attempt) if raw_attempt else "",
        retry_round=int(raw.get("retry_round") or 0),
        source=str(raw.get("source") or "live"),
        runtime=str(raw.get("runtime") or "unknown"),
        role=str(raw.get("role") or "unknown"),
        model=str(raw.get("model") or "unknown"),
        effort=str(raw.get("effort") or ""),
        session_hash=str(raw.get("session_hash") or ""),
        parent_session_hash=str(raw.get("parent_session_hash") or ""),
        skill_id=str(raw.get("skill_id") or ""),
        skill_revision=str(raw.get("skill_revision") or ""),
        skill_tier=str(raw.get("skill_tier") or ""),
        evidence_kind=str(raw.get("evidence_kind") or "loaded"),
        measurement_status=str(raw.get("measurement_status") or "observed"),
        read_count=int(raw.get("read_count") or 0),
        outcome=str(raw.get("outcome") or "unknown"),
        elapsed_ms=_opt_int(raw.get("elapsed_ms")),
        tool_calls=_opt_int(raw.get("tool_calls")),
        input_tokens=_opt_int(raw.get("input_tokens")),
        cache_read_tokens=_opt_int(raw.get("cache_read_tokens")),
        cache_write_tokens=_opt_int(raw.get("cache_write_tokens")),
        output_tokens=_opt_int(raw.get("output_tokens")),
        reasoning_tokens=_opt_int(raw.get("reasoning_tokens")),
        recorded_at=float(raw.get("recorded_at") or 0.0),
    )


def _skill_attempt_total_from_dict(raw: Mapping[str, Any], *, machine: str) -> SkillAttemptTotalRecord:
    raw_attempt = str(raw.get("attempt_id") or "")
    raw_task = str(raw.get("task_hash") or "")
    raw_run = str(raw.get("run_id") or "")
    return SkillAttemptTotalRecord(
        attempt_id=qualify_machine_key(machine, raw_attempt) if raw_attempt else "",
        task_hash=qualify_machine_key(machine, raw_task) if raw_task else "",
        run_id=qualify_machine_key(machine, raw_run) if raw_run else "",
        retry_round=int(raw.get("retry_round") or 0),
        source=str(raw.get("source") or "live"),
        runtime=str(raw.get("runtime") or "unknown"),
        role=str(raw.get("role") or "unknown"),
        model=str(raw.get("model") or "unknown"),
        effort=str(raw.get("effort") or ""),
        measurement_status=str(raw.get("measurement_status") or "observed"),
        outcome=str(raw.get("outcome") or "unknown"),
        elapsed_ms=_opt_int(raw.get("elapsed_ms")),
        tool_calls=_opt_int(raw.get("tool_calls")),
        input_tokens=_opt_int(raw.get("input_tokens")),
        cache_read_tokens=_opt_int(raw.get("cache_read_tokens")),
        cache_write_tokens=_opt_int(raw.get("cache_write_tokens")),
        output_tokens=_opt_int(raw.get("output_tokens")),
        reasoning_tokens=_opt_int(raw.get("reasoning_tokens")),
        recorded_at=float(raw.get("recorded_at") or 0.0),
    )


def _skill_evaluation_from_dict(raw: Mapping[str, Any], *, machine: str) -> SkillEvaluationRecord:
    raw_id = str(raw.get("eval_id") or "")
    det_raw = raw.get("deterministic_pass")
    return SkillEvaluationRecord(
        eval_id=qualify_machine_key(machine, raw_id) if raw_id else "",
        tier=int(raw.get("tier") or 1),
        source=str(raw.get("source") or "eval"),
        skill_id=str(raw.get("skill_id") or ""),
        skill_revision=str(raw.get("skill_revision") or ""),
        peer_skill_id=str(raw.get("peer_skill_id") or ""),
        peer_skill_revision=str(raw.get("peer_skill_revision") or ""),
        runtime=str(raw.get("runtime") or "agy"),
        model=str(raw.get("model") or ""),
        effort=str(raw.get("effort") or ""),
        method=str(raw.get("method") or ""),
        status=str(raw.get("status") or "ok"),
        blocked_reason=str(raw.get("blocked_reason") or ""),
        verdict=str(raw.get("verdict") or ""),
        sample_size=int(raw.get("sample_size") or 0),
        pass_delta_pp=_opt_float(raw.get("pass_delta_pp")),
        median_elapsed_delta_ms=_opt_float(raw.get("median_elapsed_delta_ms")),
        median_token_delta=_opt_float(raw.get("median_token_delta")),
        disagreement_count=int(raw.get("disagreement_count") or 0),
        expected_loads=int(raw.get("expected_loads") or 0),
        missed_loads=int(raw.get("missed_loads") or 0),
        unexpected_loads=int(raw.get("unexpected_loads") or 0),
        explicit_loads=int(raw.get("explicit_loads") or 0),
        deterministic_pass=None if det_raw is None else bool(det_raw),
        rubric_verdict=str(raw.get("rubric_verdict") or ""),
        metrics=dict(raw.get("metrics") or {}) if isinstance(raw.get("metrics"), Mapping) else {},
        recorded_at=float(raw.get("recorded_at") or 0.0),
    )


def _permission_request_from_dict(raw: Mapping[str, Any], *, machine: str) -> PermissionRequestRecord:
    raw_id = str(raw.get("request_id") or "")
    raw_lane = str(raw.get("lane_id") or "")
    raw_ws = str(raw.get("workspace_id") or "")
    raw_pane = str(raw.get("pane_id") or "")
    return PermissionRequestRecord(
        request_id=qualify_machine_key(machine, raw_id) if raw_id else "",
        machine=str(raw.get("machine") or machine),
        workspace_id=qualify_machine_key(machine, raw_ws) if raw_ws else "",
        space_name=str(raw.get("space_name") or ""),
        lane_id=qualify_machine_key(machine, raw_lane) if raw_lane else "",
        repo_name=str(raw.get("repo_name") or ""),
        stage=str(raw.get("stage") or ""),
        role=str(raw.get("role") or ""),
        pane_id=qualify_machine_key(machine, raw_pane) if raw_pane else "",
        agent_name=str(raw.get("agent_name") or ""),
        prompt_kind=str(raw.get("prompt_kind") or "permission"),
        tool_kind=str(raw.get("tool_kind") or "other"),
        requested_action=str(raw.get("requested_action") or ""),
        normalized_pattern=str(raw.get("normalized_pattern") or ""),
        suggested_rule=str(raw.get("suggested_rule") or ""),
        bypass_sandbox=bool(raw.get("bypass_sandbox")),
        excerpt=str(raw.get("excerpt") or ""),
        status=str(raw.get("status") or "open"),
        outcome=str(raw.get("outcome") or "open"),
        requested_at=float(raw.get("requested_at") or 0.0),
        resolved_at=_opt_float(raw.get("resolved_at")),
        wait_seconds=_opt_float(raw.get("wait_seconds")),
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
    include_labeled: bool = True,
    include_tokens: bool = True,
    include_skills: bool = True,
    include_agent_tasks: bool | None = None,
    active_only_lanes: bool = False,
    beads_repos: Sequence[Path] | None = None,
    auto_spawn_label: str = "auto-factory",
    labeled_reader: Callable[[str | Path, str], list[BeadIssue]] | None = None,
    watch_running: bool | None = None,
    max_lanes: int | None = None,
    now: float | None = None,
    host_resources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize this machine's Factory state into a compact JSON snapshot for Master HQ."""
    active_cfg = cfg or load_fleet_config()
    ref_now = time.time() if now is None else float(now)
    all_lanes = ledger.list_lanes(active_only=False)
    closed_lane_ids = {
        ln.lane_id for ln in all_lanes if ln.status in ("CLEANED", "CANCELLED")
    }
    lanes = (
        [ln for ln in all_lanes if ln.status not in ("CLEANED", "CANCELLED")]
        if active_only_lanes
        else all_lanes
    )
    releases = ledger.list_releases(active_only=False)
    open_alerts = ledger.list_alerts(open_only=True)
    recent_events = ledger.list_events(since=ref_now - 7 * 86400, limit=40)
    wiki_lock = ledger.lock_status("wiki")
    pending_wiki_deltas = [
        item.to_dict() for item in ledger.list_wiki_queue(status="pending_relay", limit=100)
    ]
    wiki_queue = ledger.wiki_queue_summary()
    token_usage = [t.to_dict() for t in ledger.list_token_usage()[-1500:]] if include_tokens else []
    eff_include_agent_tasks = include_tokens if include_agent_tasks is None else bool(include_agent_tasks)
    agent_tasks = [t.to_dict() for t in ledger.list_agent_tasks()[-1500:]] if eff_include_agent_tasks else []
    skill_observations = [r.to_dict() for r in ledger.list_skill_observations()[-1500:]] if include_skills else []
    skill_attempt_totals = [r.to_dict() for r in ledger.list_skill_attempt_totals()] if include_skills else []
    skill_evaluations = [r.to_dict() for r in ledger.list_skill_evaluations()] if include_skills else []
    permission_requests = [
        r.to_dict()
        for r in ledger.list_permission_requests(limit=500)
        if not (r.status == "open" and r.lane_id and r.lane_id in closed_lane_ids)
    ]
    agy_startup_errors = [
        r.to_dict()
        for r in ledger.list_agy_startup_errors(since=ref_now - 7 * 86400, limit=300)
    ]
    review_verdicts = (
        [
            {
                "event_id": ev.id,
                "lane_id": ev.lane_id,
                "ts": ev.created_at,
                "verdict": str((ev.payload or {}).get("verdict") or ""),
                "cap_exceeded": bool((ev.payload or {}).get("cap_exceeded", False)),
            }
            for ev in ledger.list_events(kind="review_verdict")[-500:]
        ]
        if include_tokens
        else []
    )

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
        "closed_issues": {},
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
        labeled_map: dict[str, list[str]] = {}
        lbl = str(auto_spawn_label or "").strip()
        if include_labeled and lbl:
            if labeled_reader is not None:
                candidate_repos = list(snap.get("repo_paths") or [])
            else:
                open_repo_paths = {
                    str(issue.repo_path)
                    for issue in (snap.get("issues") or [])
                    if getattr(issue, "repo_path", "")
                }
                candidate_repos = [r for r in (snap.get("repo_paths") or []) if str(r) in open_repo_paths]
            if candidate_repos:
                labeled_map = collect_labeled_ready_beads(
                    candidate_repos,
                    lbl,
                    reader=labeled_reader,
                )
        beads_payload = {
            "repos_scanned": snap.get("repos_scanned", 0),
            "repos_with_beads": snap.get("repos_with_beads", 0),
            "repo_paths": list(snap.get("repo_paths") or []),
            "status_counts": dict(snap.get("status_counts") or {}),
            "errors": dict(snap.get("errors") or {}),
            "issues": [asdict(issue) for issue in (snap.get("issues") or [])],
            "labeled_issues": {lbl: labeled_map} if (lbl and labeled_map) else {},
            "closed_issues": dict(snap.get("closed_issues") or {}),
        }

    try:
        from .capabilities import probe_agy_version

        local_agy_version = probe_agy_version()
    except Exception:
        local_agy_version = ""

    local_dotfiles_sha = _local_dotfiles_head_sha()

    if host_resources is not None:
        local_host_resources: dict[str, Any] = dict(host_resources)
    else:
        try:
            from .capabilities import probe_host_resources

            local_host_resources = probe_host_resources().to_dict()
        except Exception:
            local_host_resources = {}

    return {
        "version": 1,
        "host": active_cfg.resolved_host_name(),
        "role": active_cfg.role,
        "ts": ref_now,
        "agy_version": local_agy_version,
        "dotfiles_sha": local_dotfiles_sha,
        "host_resources": local_host_resources,
        "lanes": [ln.to_dict() for ln in lanes],
        "releases": [rel.to_dict() for rel in releases],
        "open_alerts": [a.to_dict() for a in open_alerts],
        "recent_events": [ev.to_dict() for ev in recent_events],
        "wiki_lock": wiki_lock,
        "pending_wiki_deltas": pending_wiki_deltas,
        "wiki_queue": wiki_queue,
        "agent_statuses": dict(agent_statuses or {}),
        "progress": progress_out,
        "pending_ceo_packets": [dict(p) for p in pending_ceo_packets],
        "watch_running": watch_running,
        "max_lanes": resolve_max_lanes(max_lanes, fleet_config=active_cfg),
        "max_held_lanes": resolve_max_held_lanes(None, fleet_config=active_cfg, max_lanes=resolve_max_lanes(max_lanes, fleet_config=active_cfg)),
        "token_usage": token_usage,
        "agent_tasks": agent_tasks,
        "skill_observations": skill_observations,
        "skill_attempt_totals": skill_attempt_totals,
        "skill_evaluations": skill_evaluations,
        "permission_requests": permission_requests,
        "agy_startup_errors": agy_startup_errors,
        "review_verdicts": review_verdicts,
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
    token_usage = [
        _token_usage_from_dict(item, machine=machine)
        for item in (payload.get("token_usage") or [])
        if isinstance(item, Mapping)
    ]
    raw_agent_tasks = payload.get("agent_tasks")
    agent_tasks = (
        [
            _agent_task_from_dict(item, machine=machine)
            for item in raw_agent_tasks
            if isinstance(item, Mapping)
        ]
        if isinstance(raw_agent_tasks, Sequence) and not isinstance(raw_agent_tasks, (str, bytes))
        else []
    )
    skill_observations = [
        _skill_observation_from_dict(item, machine=machine)
        for item in (payload.get("skill_observations") or [])
        if isinstance(item, Mapping)
    ]
    skill_attempt_totals = [
        _skill_attempt_total_from_dict(item, machine=machine)
        for item in (payload.get("skill_attempt_totals") or [])
        if isinstance(item, Mapping)
    ]
    skill_evaluations = [
        _skill_evaluation_from_dict(item, machine=machine)
        for item in (payload.get("skill_evaluations") or [])
        if isinstance(item, Mapping)
    ]
    permission_requests = [
        _permission_request_from_dict(item, machine=machine)
        for item in (payload.get("permission_requests") or [])
        if isinstance(item, Mapping)
    ]
    agy_startup_errors = [
        AgyStartupErrorRecord.from_dict(item, default_machine=machine)
        for item in (payload.get("agy_startup_errors") or [])
        if isinstance(item, Mapping)
    ]
    raw_review_verdicts = payload.get("review_verdicts")
    review_verdicts = (
        [dict(item) for item in raw_review_verdicts if isinstance(item, Mapping)]
        if isinstance(raw_review_verdicts, Sequence) and not isinstance(raw_review_verdicts, (str, bytes))
        else []
    )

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
    closed_issues: dict[str, str] = {}
    raw_closed = raw_beads.get("closed_issues") or {}
    if isinstance(raw_closed, Mapping):
        for k, v in raw_closed.items():
            if not k:
                continue
            raw_key = str(k)
            if ":" in raw_key:
                repo_part, issue_part = raw_key.split(":", 1)
                norm_key = f"{canonical_repo_name(repo_part, '', machine)}:{issue_part}"
            else:
                norm_key = raw_key
            closed_issues[norm_key] = _fresher_timestamp(closed_issues.get(norm_key, ""), str(v or ""))
    beads_snapshot = {
        "repos_scanned": int(raw_beads.get("repos_scanned") or 0),
        "repos_with_beads": int(raw_beads.get("repos_with_beads") or 0),
        "repo_paths": [qualify_machine_key(machine, str(p)) for p in (raw_beads.get("repo_paths") or [])],
        "status_counts": dict(raw_beads.get("status_counts") or {}),
        "errors": errors_map,
        "issues": issues,
        "labeled_issues": labeled_issues_out,
        "closed_issues": closed_issues,
    }

    packets: list[dict[str, Any]] = []
    for pkt in payload.get("pending_ceo_packets") or []:
        if isinstance(pkt, Mapping):
            copy_pkt = dict(pkt)
            copy_pkt.setdefault("machine", machine)
            packets.append(copy_pkt)

    raw_watch = payload.get("watch_running")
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
        pending_wiki_deltas=[
            dict(d) for d in (payload.get("pending_wiki_deltas") or []) if isinstance(d, Mapping)
        ],
        wiki_queue=dict(payload.get("wiki_queue") or {}) if isinstance(payload.get("wiki_queue"), Mapping) else {},
        watch_running=bool(raw_watch) if isinstance(raw_watch, bool) else None,
        max_lanes=_parse_positive_int(payload.get("max_lanes")),
        max_held_lanes=_parse_positive_int(payload.get("max_held_lanes")),
        token_usage=token_usage,
        agent_tasks=agent_tasks,
        skill_observations=skill_observations,
        skill_attempt_totals=skill_attempt_totals,
        skill_evaluations=skill_evaluations,
        permission_requests=permission_requests,
        agy_startup_errors=agy_startup_errors,
        review_verdicts=review_verdicts,
        agy_version=str(payload.get("agy_version") or "").strip(),
        dotfiles_sha=str(payload.get("dotfiles_sha") or "").strip(),
        host_resources=dict(payload.get("host_resources") or {}) if isinstance(payload.get("host_resources"), Mapping) else {},
    )


_FLEET_CACHE_VERSION = 1
_FLEET_CACHE_LOCK = threading.Lock()
_HEAVY_SNAPSHOT_KEYS: tuple[str, ...] = (
    "beads_snapshot",
    "token_usage",
    "agent_tasks",
    "skill_observations",
    "skill_attempt_totals",
    "skill_evaluations",
)


def default_fleet_cache_path() -> Path:
    env_path = os.environ.get("FACTORY_FLEET_CACHE", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local/state")
    return base / "factory" / "fleet-cache.json"


def _core_fleet_cache_path(cache_path: Path) -> Path:
    return cache_path.with_name(f"{cache_path.stem}.core{cache_path.suffix}")


def _strip_heavy_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _HEAVY_SNAPSHOT_KEYS}


def _load_fleet_cache_doc(cache_path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == _FLEET_CACHE_VERSION and isinstance(raw.get("machines"), dict):
            return raw
    except (OSError, ValueError):
        pass
    return {"version": _FLEET_CACHE_VERSION, "machines": {}}


def _save_fleet_cache_doc(cache_path: Path, doc: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _merge_fleet_cache_entry(
    existing: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    *,
    now_ts: float,
    include_beads: bool,
    include_labeled: bool,
    include_tokens: bool,
    include_skills: bool,
    active_only_lanes: bool,
) -> dict[str, Any]:
    prev_payload = dict(existing.get("payload") or {}) if isinstance(existing, Mapping) else {}
    prev_ts = dict(existing.get("section_ts") or {}) if isinstance(existing, Mapping) else {}
    merged = dict(prev_payload)
    for k, v in payload.items():
        if k == "beads_snapshot" and not include_beads:
            continue
        if k in ("token_usage", "agent_tasks") and not include_tokens:
            continue
        if k in ("skill_observations", "skill_attempt_totals", "skill_evaluations") and not include_skills:
            continue
        if k == "lanes" and active_only_lanes and prev_payload.get("lanes"):
            merged[k] = v
            continue
        merged[k] = v
    section_ts = dict(prev_ts)
    section_ts["core"] = now_ts
    if not active_only_lanes:
        section_ts["all_lanes"] = now_ts
    if include_beads:
        section_ts["beads"] = now_ts
        if include_labeled:
            section_ts["labeled"] = now_ts
    if include_tokens:
        section_ts["tokens"] = now_ts
    if include_skills:
        section_ts["skills"] = now_ts
    return {"payload": merged, "section_ts": section_ts, "updated_at": now_ts}


def _cache_entry_satisfies(
    entry: Mapping[str, Any] | None,
    *,
    now_ts: float,
    max_cache_age_s: float,
    beads_cache_age_s: float,
    tokens_cache_age_s: float,
    skills_cache_age_s: float,
    include_beads: bool,
    include_labeled: bool,
    include_tokens: bool,
    include_skills: bool,
    active_only_lanes: bool,
) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    payload = entry.get("payload")
    section_ts = entry.get("section_ts")
    if not isinstance(payload, Mapping) or not isinstance(section_ts, Mapping):
        return None
    core_ts = float(section_ts.get("core") or 0.0)
    if core_ts <= 0.0 or (now_ts - core_ts) > max_cache_age_s:
        return None
    if not active_only_lanes:
        all_lanes_ts = float(section_ts.get("all_lanes") or 0.0)
        if all_lanes_ts <= 0.0 or (now_ts - all_lanes_ts) > max_cache_age_s:
            return None
    if include_beads:
        b_ts = float(section_ts.get("beads") or 0.0)
        if b_ts <= 0.0 or (now_ts - b_ts) > beads_cache_age_s:
            return None
        if include_labeled:
            l_ts = float(section_ts.get("labeled") or 0.0)
            if l_ts <= 0.0 or (now_ts - l_ts) > beads_cache_age_s:
                return None
    if include_tokens:
        t_ts = float(section_ts.get("tokens") or 0.0)
        if t_ts <= 0.0 or (now_ts - t_ts) > tokens_cache_age_s:
            return None
    if include_skills:
        s_ts = float(section_ts.get("skills") or 0.0)
        if s_ts <= 0.0 or (now_ts - s_ts) > skills_cache_age_s:
            return None
    out = dict(payload)
    if active_only_lanes and isinstance(out.get("lanes"), list):
        out["lanes"] = [
            ln for ln in out["lanes"] if isinstance(ln, Mapping) and ln.get("status") not in ("CLEANED", "CANCELLED")
        ]
    if not include_beads:
        out["beads_snapshot"] = {}
    if not include_tokens:
        out["token_usage"] = []
        out["agent_tasks"] = []
    if not include_skills:
        out["skill_observations"] = []
        out["skill_attempt_totals"] = []
        out["skill_evaluations"] = []
    return out


def load_cached_fleet_snapshots(
    cfg: FleetConfig | None = None,
    *,
    cache_path: Path | None = None,
    max_age_s: float | None = None,
) -> list[RemoteHostSnapshot]:
    """Load cached remote host snapshots from disk without SSH or network calls."""
    if cfg is not None and not cfg.auto_discover_hc and not cfg.machines:
        return []
    cpath = cache_path if cache_path is not None else default_fleet_cache_path()
    core_cpath = _core_fleet_cache_path(cpath)
    doc = _load_fleet_cache_doc(core_cpath) if core_cpath.is_file() else {"version": _FLEET_CACHE_VERSION, "machines": {}}
    machines_map = doc.get("machines") if isinstance(doc.get("machines"), dict) else {}
    if not machines_map and cpath.is_file():
        doc = _load_fleet_cache_doc(cpath)
        machines_map = doc.get("machines") if isinstance(doc.get("machines"), dict) else {}
    if not machines_map:
        return []

    allow_set = {m.strip() for m in cfg.allow_machines if m.strip()} if cfg is not None and cfg.allow_machines else None
    configured_set = (
        {m.strip() for m in cfg.machines if m.strip()}
        if cfg is not None and not cfg.auto_discover_hc
        else None
    )
    now = time.time()
    snapshots: list[RemoteHostSnapshot] = []
    for machine_name in sorted(machines_map):
        if allow_set is not None and machine_name not in allow_set:
            continue
        if configured_set is not None and machine_name not in configured_set:
            continue
        entry = machines_map.get(machine_name)
        if not isinstance(entry, Mapping):
            continue
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            continue
        if max_age_s is not None:
            section_ts = entry.get("section_ts") if isinstance(entry.get("section_ts"), Mapping) else {}
            ts_val = section_ts.get("core")
            if ts_val is None:
                ts_val = entry.get("updated_at")
            try:
                age = now - float(ts_val)
            except (TypeError, ValueError):
                continue
            if age > max_age_s:
                continue
        snapshots.append(deserialize_remote_snapshot(machine_name, payload, state="cached"))
    return snapshots


def collect_fleet_snapshots(
    cfg: FleetConfig,
    *,
    include_beads: bool = True,
    include_labeled: bool = True,
    include_skills: bool = True,
    include_tokens: bool = True,
    active_only_lanes: bool = False,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    machines_override: Sequence[FleetMachine] | None = None,
    fetch_fn: Callable[[str, Sequence[str], float], dict[str, Any]] | None = None,
    max_workers: int = 4,
    max_cache_age_s: float | None = None,
    beads_cache_age_s: float | None = None,
    tokens_cache_age_s: float | None = None,
    skills_cache_age_s: float | None = None,
    cache_path: Path | None = None,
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
    elif not include_labeled:
        snapshot_argv.append("--no-labeled")
    if not include_skills:
        snapshot_argv.append("--no-skills")
    if not include_tokens:
        snapshot_argv.append("--no-tokens")
    if active_only_lanes:
        snapshot_argv.append("--active-only")

    fallback_argv = [a for a in snapshot_argv if a not in ("--no-tokens", "--active-only", "--no-labeled")]

    use_disk_cache = (fetch_fn is None and machines_override is None) or cache_path is not None
    cpath = cache_path if cache_path is not None else default_fleet_cache_path()
    core_cpath = _core_fleet_cache_path(cpath)
    core_only = not include_beads and not include_tokens and not include_skills
    now_ts = time.time()
    if use_disk_cache and max_cache_age_s is not None and max_cache_age_s > 0.0:
        if core_only and core_cpath.is_file():
            cache_doc = _load_fleet_cache_doc(core_cpath)
        else:
            cache_doc = _load_fleet_cache_doc(cpath)
    else:
        cache_doc = {"version": _FLEET_CACHE_VERSION, "machines": {}}
    cached_machines: dict[str, Any] = dict(cache_doc.get("machines") or {})
    fresh_payloads: dict[str, dict[str, Any]] = {}
    fresh_lock = threading.Lock()

    eff_beads_age = float(beads_cache_age_s) if beads_cache_age_s is not None else max(60.0, float(max_cache_age_s or 0.0))
    eff_tokens_age = float(tokens_cache_age_s) if tokens_cache_age_s is not None else max(60.0, float(max_cache_age_s or 0.0))
    eff_skills_age = float(skills_cache_age_s) if skills_cache_age_s is not None else max(60.0, float(max_cache_age_s or 0.0))

    def _call_snapshot(machine_name: str, argv: list[str]) -> dict[str, Any]:
        if fetch_fn is not None:
            return fetch_fn(machine_name, argv, cfg.poll_timeout_s)
        return run_remote_factory_json(
            machine_name,
            argv,
            hc_binary=hc_binary,
            remote_factory_bin=remote_factory_bin,
            timeout_s=cfg.poll_timeout_s,
        )

    def _poll_one(m: FleetMachine) -> RemoteHostSnapshot:
        if not m.connected:
            return RemoteHostSnapshot(
                machine=m.name,
                state=m.state,
                ok=False,
                error=m.why or m.state,
            )
        if use_disk_cache and max_cache_age_s is not None and max_cache_age_s > 0.0:
            hit = _cache_entry_satisfies(
                cached_machines.get(m.name),
                now_ts=now_ts,
                max_cache_age_s=float(max_cache_age_s),
                beads_cache_age_s=eff_beads_age,
                tokens_cache_age_s=eff_tokens_age,
                skills_cache_age_s=eff_skills_age,
                include_beads=include_beads,
                include_labeled=include_labeled,
                include_tokens=include_tokens,
                include_skills=include_skills,
                active_only_lanes=active_only_lanes,
            )
            if hit is not None:
                return deserialize_remote_snapshot(m.name, hit, state=m.state)
        try:
            try:
                payload = _call_snapshot(m.name, snapshot_argv)
            except Exception as exc:
                if fallback_argv != snapshot_argv and "unrecognized arguments" in str(exc).lower():
                    payload = _call_snapshot(m.name, fallback_argv)
                else:
                    raise
            if use_disk_cache and isinstance(payload, Mapping):
                with fresh_lock:
                    fresh_payloads[m.name] = dict(payload)
            return deserialize_remote_snapshot(m.name, payload, state=m.state)
        except Exception as exc:
            return RemoteHostSnapshot(
                machine=m.name,
                state=m.state,
                ok=False,
                error=str(exc),
            )

    if len(machines) == 1:
        results = [_poll_one(machines[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(machines))) as pool:
            results = list(pool.map(_poll_one, machines))

    if use_disk_cache and fresh_payloads:
        with _FLEET_CACHE_LOCK:
            save_ts = time.time()
            core_doc = _load_fleet_cache_doc(core_cpath)
            core_map = dict(core_doc.get("machines") or {})
            for m_name, payload in fresh_payloads.items():
                core_map[m_name] = _merge_fleet_cache_entry(
                    core_map.get(m_name),
                    _strip_heavy_payload(payload),
                    now_ts=save_ts,
                    include_beads=False,
                    include_labeled=False,
                    include_tokens=False,
                    include_skills=False,
                    active_only_lanes=active_only_lanes,
                )
            _save_fleet_cache_doc(core_cpath, {"version": _FLEET_CACHE_VERSION, "machines": core_map})

            latest_doc = _load_fleet_cache_doc(cpath)
            machines_map = dict(latest_doc.get("machines") or {})
            for m_name, payload in fresh_payloads.items():
                machines_map[m_name] = _merge_fleet_cache_entry(
                    machines_map.get(m_name),
                    payload,
                    now_ts=save_ts,
                    include_beads=include_beads,
                    include_labeled=include_labeled,
                    include_tokens=include_tokens,
                    include_skills=include_skills,
                    active_only_lanes=active_only_lanes,
                )
            _save_fleet_cache_doc(cpath, {"version": _FLEET_CACHE_VERSION, "machines": machines_map})

    return results


def _is_superseded_by_closed(issue: BeadIssue, closed_ts_str: str | None) -> bool:
    if closed_ts_str is None:
        return False
    issue_ts = parse_iso_timestamp(issue.updated_at)
    if issue_ts is None:
        issue_ts = parse_iso_timestamp(issue.created_at)
    closed_ts = parse_iso_timestamp(closed_ts_str)
    if issue_ts is None or closed_ts is None:
        return True
    return closed_ts >= issue_ts


def _normalize_closed_map(raw_closed: Mapping[str, Any] | None, machine: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw_closed, Mapping):
        return out
    for k, v in raw_closed.items():
        if not k:
            continue
        raw_key = str(k)
        if ":" in raw_key:
            repo_part, issue_part = raw_key.split(":", 1)
            norm_key = f"{canonical_repo_name(repo_part, '', machine)}:{issue_part}"
        else:
            norm_key = raw_key
        out[norm_key] = _fresher_timestamp(out.get(norm_key, ""), str(v or ""))
    return out


def merge_fleet_agent_tasks(
    local_tasks: Sequence[AgentTaskRecord],
    remote_snapshots: Sequence[RemoteHostSnapshot],
    *,
    lane_ids: set[str] | None = None,
    since: float | None = None,
) -> dict[str, Any]:
    """Merge local and remote worker `agent_tasks` into unified stats schema."""
    combined: list[AgentTaskRecord] = list(local_tasks)
    for snap in remote_snapshots:
        if not snap.ok:
            continue
        combined.extend(getattr(snap, "agent_tasks", ()) or ())
    return compute_agent_task_stats(combined, lane_ids=lane_ids, since=since)


def merge_beads_snapshots(
    local_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot],
) -> dict[str, Any]:
    """Merge and deduplicate local and remote beads snapshots for Master HQ TUI."""
    repos_scanned = int(local_snapshot.get("repos_scanned") or 0)
    repos_with_beads = int(local_snapshot.get("repos_with_beads") or 0)
    repo_paths = list(local_snapshot.get("repo_paths") or [])
    raw_issues: list[BeadIssue] = list(local_snapshot.get("issues") or [])
    raw_status_counts: dict[str, int] = {
        str(k): int(v or 0)
        for k, v in (local_snapshot.get("status_counts") or {}).items()
    }
    errors: dict[str, str] = dict(local_snapshot.get("errors") or {})
    merged_closed: dict[str, str] = _normalize_closed_map(local_snapshot.get("closed_issues"))

    for snap in remote_snapshots:
        if not snap.ok:
            continue
        rb = snap.beads_snapshot or {}
        repos_scanned += int(rb.get("repos_scanned") or 0)
        repos_with_beads += int(rb.get("repos_with_beads") or 0)
        repo_paths.extend(rb.get("repo_paths") or [])
        raw_issues.extend(rb.get("issues") or [])
        for k, v in (rb.get("status_counts") or {}).items():
            raw_status_counts[str(k)] = raw_status_counts.get(str(k), 0) + int(v or 0)
        for k, v in (rb.get("errors") or {}).items():
            errors[k] = str(v)
        for ck, cv in _normalize_closed_map(rb.get("closed_issues"), machine=snap.machine).items():
            merged_closed[ck] = _fresher_timestamp(merged_closed.get(ck, ""), cv)

    deduped_by_key: dict[tuple[str, str], BeadIssue] = {}
    dropped_status_counts: dict[str, int] = {}

    for issue in raw_issues:
        canon_repo = canonical_repo_name(issue.repo, issue.repo_path, issue.machine)
        key = (canon_repo, issue.id)
        existing = deduped_by_key.get(key)
        if existing is None:
            deduped_by_key[key] = issue
            continue
        winner = choose_authoritative_record(existing, issue)
        loser = issue if winner is existing else existing
        deduped_by_key[key] = winner
        loser_status = loser.status.strip().lower() or "unknown"
        dropped_status_counts[loser_status] = dropped_status_counts.get(loser_status, 0) + 1

    issues: list[BeadIssue] = []
    for (canon_repo, issue_id), issue in deduped_by_key.items():
        status_norm = issue.status.strip().lower() or "unknown"
        closed_ts = merged_closed.get(f"{canon_repo}:{issue_id}")
        if status_norm in EXCLUDED_STATUSES or _is_superseded_by_closed(issue, closed_ts):
            dropped_status_counts[status_norm] = dropped_status_counts.get(status_norm, 0) + 1
            continue
        issues.append(issue)

    if raw_status_counts:
        status_counts: dict[str, int] = {}
        for k, v in raw_status_counts.items():
            remaining = max(0, int(v) - dropped_status_counts.get(k, 0))
            if remaining > 0:
                status_counts[k] = remaining
    else:
        status_counts = {}
        for issue in issues:
            sk = issue.status.strip().lower() or "unknown"
            status_counts[sk] = status_counts.get(sk, 0) + 1

    if raw_issues:
        unique_repos = {
            canonical_repo_name(i.repo, i.repo_path, i.machine) or i.repo_path or i.repo
            for i in issues
        }
        repos_with_beads = len(unique_repos)

    issues.sort(key=lambda issue: (*issue.sort_key(), issue.repo))
    return {
        "repos_scanned": repos_scanned,
        "repos_with_beads": repos_with_beads,
        "repo_paths": repo_paths,
        "issues": issues,
        "closed_issues": merged_closed,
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
                resolve_hc_binary(hc_binary),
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
    target_status = ""
    _SHELL_AGENTS = frozenset({"", "shell", "zsh", "bash", "sh", "fish"})

    def _find_ceo_in_terminals(terminals: Any, *, trust_label_filter: bool = False) -> tuple[str, str] | None:
        if not isinstance(terminals, list):
            return None
        fallback_hq: tuple[str, str] | None = None
        for term in terminals:
            if not isinstance(term, dict):
                continue
            addr = str(term.get("address") or "")
            if not addr.startswith(prefix):
                continue
            state = str(term.get("state") or "").strip().lower()
            if state in ("finished", "exited", "dead"):
                continue
            term_status = str(term.get("agent_status") or term.get("status") or "").strip().lower()
            if trust_label_filter:
                return (addr, term_status)
            labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
            name = str(labels.get("factory.agent") or term.get("name") or "").strip().lower()
            if name == "ceo":
                return (addr, term_status)
            where = str(term.get("where") or "").strip().lower()
            agent_kind = str(term.get("agent") or "").strip().lower()
            if fallback_hq is None and where.startswith("factory-hq") and agent_kind not in _SHELL_AGENTS:
                fallback_hq = (addr, term_status)
        return fallback_hq

    bin_name = hc_binary if run_fn is not None else resolve_hc_binary(hc_binary)
    try:
        ls_labeled = _call([bin_name, "ls", "--json", "--label", "factory.agent=ceo"], 5.0)
        labeled_terms = ls_labeled.get("terminals") if isinstance(ls_labeled, dict) else None
        found = _find_ceo_in_terminals(labeled_terms, trust_label_filter=True)
        if not found:
            ls_res = _call([bin_name, "ls", "--json"], 5.0)
            terminals = ls_res.get("terminals") if isinstance(ls_res, dict) else None
            found = _find_ceo_in_terminals(terminals, trust_label_filter=False)
        if found:
            target_addr, target_status = found
    except Exception as exc:
        return (False, f"master ceo discovery failed: {exc}")

    if not target_addr:
        return (False, f"no live ceo terminal found on master {master_machine!r}")
    if target_status in ("working", "blocked"):
        return (False, f"master ceo busy ({target_status}) at {target_addr}")

    msg = f"FACTORY_EVENT {json.dumps(enriched, ensure_ascii=False, sort_keys=True)}"
    try:
        send_res = _call([bin_name, "send", "--json", target_addr, msg], 15.0)
        if isinstance(send_res, dict) and (send_res.get("started") is False or send_res.get("ok") is False):
            return (False, f"master ceo send not started at {target_addr}")
        return (True, target_addr)
    except Exception as exc:
        return (False, f"hc send to {target_addr} failed: {exc}")


def relay_wiki_delta_to_master(
    master_machine: str,
    delta_payload: Mapping[str, Any],
    *,
    replace: bool = False,
    hc_binary: str = "hc",
    timeout_s: float = 20.0,
    run_fn: Callable[[str, Sequence[str], float], dict[str, Any]] | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Push-relay a validated wiki delta receipt to Master HQ over `hc exec`."""
    if not master_machine:
        return False, "master_machine is not configured"
    try:
        b64 = encode_delta_b64(delta_payload)
        argv = ["wiki", "enqueue", "--payload-b64", b64, "--no-relay"]
        if replace:
            argv.append("--replace")
        argv.append("--json")
        if run_fn is not None:
            res = run_fn(master_machine, argv, timeout_s)
        else:
            res = run_remote_factory_json(
                master_machine,
                argv,
                hc_binary=hc_binary,
                timeout_s=timeout_s,
            )
        return True, res if isinstance(res, dict) else {"result": res}
    except Exception as exc:
        return False, str(exc)


_FACTORY_AGENT_NAME_RE = re.compile(r"^(?:brain|build|orch)-|^(?:ceo|proactive)$", re.IGNORECASE)
_FACTORY_SPACE_NAMES = frozenset(
    {"factory-hq", "factory-proactive", "factory-worker", "factory-decisions", "factory-deployments"}
)
_NON_LIVE_TERMINAL_STATES = frozenset({"finished", "exited", "dead"})
_SHELL_KINDS = frozenset({"", "shell", "zsh", "bash", "sh", "fish"})


def _is_factory_agent_record(
    *,
    role: str,
    labels: Mapping[str, Any],
    name: str,
    space: str,
) -> bool:
    if role:
        return True
    if labels.get("factory.agent") or labels.get("factory.pipeline"):
        return True
    if name and _FACTORY_AGENT_NAME_RE.match(name):
        return True
    base_space = space.split(" / ", 1)[0].strip().lower() if space else ""
    if base_space in _FACTORY_SPACE_NAMES:
        return True
    return False


def _normalize_agent_record(
    item: Mapping[str, Any],
    *,
    include_shells: bool = False,
    local_only: bool = False,
    from_local_fallback: bool = False,
) -> dict[str, Any] | None:
    top_state = str(item.get("state") or "").strip().lower()
    if top_state in _NON_LIVE_TERMINAL_STATES:
        return None
    pane_id = str(item.get("pane_id") or "").strip()
    addr = str(item.get("address") or "").strip()
    if not addr and from_local_fallback:
        addr = pane_id
    if not addr:
        return None
    if "/" in addr:
        machine, local_addr = addr.split("/", 1)
    else:
        machine, local_addr = ("local", addr)
    if local_only and machine != "local":
        return None

    labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
    role = str(labels.get("factory.agent") or "").strip()
    raw_kind = (
        labels.get("factory.kind")
        or item.get("agent")
        or item.get("kind")
        or item.get("agent_kind")
        or ""
    )
    kind = str(raw_kind).strip()
    where = str(item.get("where") or item.get("space") or item.get("workspace") or "").strip()
    if not role and kind.lower() not in _SHELL_KINDS:
        where_l = where.lower()
        if where_l.startswith("factory-hq"):
            role = "ceo"
        elif where_l.startswith("factory-proactive"):
            role = "proactive"
    raw_status = item.get("status")
    status_kind = ""
    if isinstance(raw_status, dict):
        status = str(raw_status.get("state") or "").strip()
        status_kind = str(raw_status.get("kind") or "").strip()
    else:
        status = str(item.get("agent_status") or raw_status or "").strip()
        status_kind = str(item.get("status_kind") or "").strip()
    raw_name = str(item.get("name") or "").strip()
    name = role or raw_name
    if not include_shells and not (role or status or (kind and kind.lower() not in _SHELL_KINDS)):
        return None
    space = str(labels.get("herdr.space") or where)
    origin = "factory" if _is_factory_agent_record(role=role, labels=labels, name=name or raw_name, space=space) else "personal"
    return {
        "address": addr,
        "local_address": local_addr,
        "machine": machine,
        "pane_id": pane_id,
        "name": name or local_addr,
        "role": role,
        "kind": kind or "shell",
        "status": status or str(item.get("state") or "live"),
        "status_kind": status_kind,
        "origin": origin,
        "space": space,
        "cwd": str(item.get("cwd") or ""),
        "parent": str(item.get("parent") or ""),
    }


def list_fleet_agents(
    *,
    hc_binary: str = "hc",
    include_shells: bool = False,
    local_only: bool = False,
    dry_run: bool = False,
    run_fn: Callable[[list[str], float | None], Any] | None = None,
    local_fallback_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """List live agents (and optionally all terminals) across local and connected `hc` machines."""
    terminals: list[Any] | None = None
    if not dry_run:
        try:
            if run_fn is not None:
                raw = run_fn([hc_binary, "ls", "--json"], 5.0)
            else:
                raw = run_cli([resolve_hc_binary(hc_binary), "ls", "--json"], timeout=5.0, parse_json=True)
            raw_terms = raw.get("terminals") if isinstance(raw, dict) else None
            if isinstance(raw_terms, list):
                terminals = raw_terms
        except (HerdrError, OSError):
            terminals = None

    from_fallback = False
    if (terminals is None or not terminals) and local_fallback_fn is not None:
        try:
            fb_items = list(local_fallback_fn() or ())
        except (HerdrError, OSError):
            fb_items = []
        if fb_items:
            terminals = fb_items
            from_fallback = True

    if not terminals:
        return []

    out: list[dict[str, Any]] = []
    for item in terminals:
        if not isinstance(item, Mapping):
            continue
        rec = _normalize_agent_record(
            item,
            include_shells=include_shells,
            local_only=local_only,
            from_local_fallback=from_fallback,
        )
        if rec is not None:
            out.append(rec)
    out.sort(key=lambda a: ("" if a["machine"] == "local" else a["machine"], a["name"], a["address"]))
    return out


def _strip_machine_for_match(value: str | None) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw:
        return ("", "")
    if ":" in raw:
        head, tail = raw.split(":", 1)
        if head and tail and not tail.startswith("/"):
            return (head, tail)
    if "/" in raw:
        head, tail = raw.split("/", 1)
        if head and tail:
            return (head, tail)
    return ("", raw)


def enrich_fleet_agents(
    agents: Sequence[Mapping[str, Any]],
    lanes: Sequence[LaneRecord],
    *,
    local_host: str | None = None,
) -> list[dict[str, Any]]:
    """Attach matching lane metadata (`lane_id`, `issue_id`, `repo_name`, `stage`, `lane_status`)."""
    local_names = {"", "local"}
    if local_host:
        local_names.add(str(local_host).strip())

    def _norm_host(machine: str) -> str:
        m = str(machine or "").strip()
        return "local" if m in local_names else m

    by_role_name: dict[tuple[str, str], LaneRecord] = {}
    by_pane: dict[tuple[str, str], LaneRecord] = {}
    by_space: dict[tuple[str, str], LaneRecord] = {}
    for ln in lanes:
        m_key = _norm_host(ln.machine or "")
        _, bare_lane_id = split_machine_key(ln.lane_id)
        if bare_lane_id:
            for prefix in ("orch", "brain", "build"):
                by_role_name.setdefault((m_key, f"{prefix}-{bare_lane_id}".lower()), ln)
            by_space.setdefault((m_key, bare_lane_id.lower()), ln)
        for p_attr in (ln.orch_pane, ln.brain_pane, ln.build_pane):
            if p_attr:
                pm, bare_p = _strip_machine_for_match(p_attr)
                if bare_p:
                    by_pane.setdefault((_norm_host(pm or ln.machine or ""), bare_p), ln)
        if ln.workspace_id:
            wm, bare_ws = _strip_machine_for_match(ln.workspace_id)
            if bare_ws:
                by_space.setdefault((_norm_host(wm or ln.machine or ""), bare_ws.lower()), ln)

    out: list[dict[str, Any]] = []
    for ag in agents:
        rec = dict(ag)
        ag_host = _norm_host(str(rec.get("machine") or "local"))
        matched: LaneRecord | None = None
        for cand in (str(rec.get("role") or ""), str(rec.get("name") or "")):
            c_low = cand.strip().lower()
            if c_low and (ag_host, c_low) in by_role_name:
                matched = by_role_name[(ag_host, c_low)]
                break
        if matched is None:
            for p_cand in (str(rec.get("pane_id") or ""), str(rec.get("local_address") or ""), str(rec.get("address") or "")):
                _, bare_p = _strip_machine_for_match(p_cand)
                if bare_p and (ag_host, bare_p) in by_pane:
                    matched = by_pane[(ag_host, bare_p)]
                    break
        if matched is None:
            sp_raw = str(rec.get("space") or "").strip()
            base_sp = sp_raw.split(" / ", 1)[0].strip().lower() if sp_raw else ""
            if base_sp and (ag_host, base_sp) in by_space:
                matched = by_space[(ag_host, base_sp)]
        if matched is not None:
            rec["lane_id"] = matched.lane_id
            rec["issue_id"] = matched.issue_id
            rec["repo_name"] = matched.repo_name
            rec["stage"] = matched.stage
            rec["lane_status"] = matched.status
        else:
            rec.setdefault("lane_id", "")
            rec.setdefault("issue_id", "")
            rec.setdefault("repo_name", "")
            rec.setdefault("stage", "")
            rec.setdefault("lane_status", "")
        out.append(rec)
    return out


def _classify_agent_status(status: str, status_kind: str = "") -> tuple[str, bool]:
    st_l = str(status or "").strip().lower()
    sk_l = str(status_kind or "").strip().lower()
    if st_l == "working":
        return ("working", False)
    if st_l in ("blocked", "error"):
        return ("blocked", sk_l == "permission")
    if st_l == "done":
        return ("done", False)
    return ("idle", False)


def summarize_fleet_agents(agents: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute counts by status, origin, and host for live agent records."""
    counts = {
        "working": 0,
        "blocked": 0,
        "permission": 0,
        "idle": 0,
        "done": 0,
    }
    origin_counts = {"factory": 0, "personal": 0}
    factory_working = 0
    personal_working = 0
    hosts_map: dict[str, dict[str, Any]] = {}

    for ag in agents:
        raw_status = str(ag.get("status") or "")
        raw_sk = str(ag.get("status_kind") or "")
        bucket, is_perm = _classify_agent_status(raw_status, raw_sk)
        counts[bucket] += 1
        if is_perm:
            counts["permission"] += 1

        origin = "factory" if str(ag.get("origin") or "").strip().lower() == "factory" else "personal"
        origin_counts[origin] += 1
        if bucket == "working":
            if origin == "factory":
                factory_working += 1
            else:
                personal_working += 1

        machine = str(ag.get("machine") or "local").strip() or "local"
        host_entry = hosts_map.get(machine)
        if host_entry is None:
            host_entry = {
                "machine": machine,
                "online": 0,
                "working": 0,
                "blocked": 0,
                "permission": 0,
                "idle": 0,
                "done": 0,
                "factory": 0,
                "factory_working": 0,
                "personal": 0,
                "personal_working": 0,
            }
            hosts_map[machine] = host_entry
        host_entry["online"] += 1
        host_entry[bucket] += 1
        if is_perm:
            host_entry["permission"] += 1
        host_entry[origin] += 1
        if bucket == "working":
            host_entry[f"{origin}_working"] += 1

    by_host = sorted(
        hosts_map.values(),
        key=lambda h: ("" if h["machine"] == "local" else h["machine"],),
    )
    return {
        "online": len(agents),
        "working": counts["working"],
        "blocked": counts["blocked"],
        "permission": counts["permission"],
        "idle": counts["idle"],
        "done": counts["done"],
        "factory": origin_counts["factory"],
        "factory_working": factory_working,
        "personal": origin_counts["personal"],
        "personal_working": personal_working,
        "hosts_online": len(by_host),
        "by_status": {
            "working": counts["working"],
            "blocked": counts["blocked"],
            "permission": counts["permission"],
            "idle": counts["idle"],
            "done": counts["done"],
        },
        "by_origin": {
            "factory": origin_counts["factory"],
            "personal": origin_counts["personal"],
        },
        "by_host": by_host,
    }


def format_agent_summary_line(summary: Mapping[str, Any]) -> str:
    """Format a compact single-line summary of online and working agents."""
    online = int(summary.get("online") or 0)
    working = int(summary.get("working") or 0)
    blocked = int(summary.get("blocked") or 0)
    hosts = int(summary.get("hosts_online") or 0)
    fac = int(summary.get("factory") or 0)
    fac_w = int(summary.get("factory_working") or 0)
    per = int(summary.get("personal") or 0)
    per_w = int(summary.get("personal_working") or 0)
    host_word = "host" if hosts == 1 else "hosts"
    line = f"Agents: {working} working · {online} online · {hosts} {host_word} (factory {fac_w}/{fac}, personal {per_w}/{per})"
    if blocked > 0:
        line += f" · {blocked} blocked"
    return line


def format_fleet_agents_text(
    agents: Sequence[Mapping[str, Any]],
    *,
    summary: Mapping[str, Any] | None = None,
    empty_message: str = "(no live agents found)",
) -> str:
    """Render a compact table of addressable agents across local and connected nodes."""
    if not agents:
        if summary is not None and int(summary.get("online") or 0) > 0:
            return f"{format_agent_summary_line(summary)}\n(no matching agents)"
        return empty_message
    eff_summary = summary if summary is not None else summarize_fleet_agents(agents)
    rows = [
        format_agent_summary_line(eff_summary),
        "MACHINE          ORIGIN   ADDRESS              NAME                   KIND        STATUS     LANE/SPACE           CWD",
        f"{'-' * 124}",
    ]
    for ag in agents:
        lane_or_space = str(ag.get("lane_id") or "")
        if lane_or_space and ag.get("stage"):
            lane_or_space = f"{lane_or_space} ({ag.get('stage')})"
        if not lane_or_space:
            lane_or_space = str(ag.get("space") or "")
        rows.append(
            f"{str(ag.get('machine') or 'local')[:16]:<16} "
            f"{str(ag.get('origin') or 'personal')[:8]:<8} "
            f"{str(ag.get('address') or '')[:20]:<20} "
            f"{str(ag.get('name') or '')[:22]:<22} "
            f"{str(ag.get('kind') or '')[:11]:<11} "
            f"{str(ag.get('status') or '')[:10]:<10} "
            f"{lane_or_space[:20]:<20} "
            f"{str(ag.get('cwd') or '')[:28]}"
        )
    return "\n".join(rows)


def format_fleet_status_text(
    local_host: str,
    local_role: str,
    local_lanes: Sequence[LaneRecord],
    local_alerts: Sequence[AlertRecord],
    remote_snapshots: Sequence[RemoteHostSnapshot],
    *,
    local_max_lanes: int | None = None,
) -> str:
    """Render a compact table summarizing local + remote fleet hosts."""
    local_active = sum(1 for ln in local_lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED", "HELD"))
    local_held = sum(1 for ln in local_lanes if ln.status == "HELD")
    local_blocked = sum(
        1
        for ln in local_lanes
        if ln.status in ("BLOCKED", "NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE", "AWAIT_INTAKE", "WAIT_WIKI_LOCK", "ESCALATED")
    )
    local_active_str = f"{local_active}/{local_max_lanes}" if local_max_lanes else str(local_active)
    local_detail = f"(this host, {local_held} held)" if local_held else "(this host)"
    rows = [
        f"HOST                 ROLE        STATE        ACTIVE  BLOCKED  ALERTS  DETAIL",
        f"{'-' * 82}",
        f"{local_host[:20]:<20} {local_role:<11} {'local':<12} {local_active_str:<7} {local_blocked:<8} {len(local_alerts):<7} {local_detail}",
    ]
    for snap in remote_snapshots:
        s = snap.summary_dict()
        state_str = s["state"] if s["ok"] else f"{s['state']}!"
        if not s["ok"]:
            detail = s["error"]
        else:
            held_n = int(s.get("held_lanes") or 0)
            held_bit = f", {held_n} held" if held_n else ""
            detail = f"{s['open_beads']} beads, {s['active_releases']} rel{held_bit}"
        remote_max = s.get("max_lanes")
        active_str = f"{s['active_lanes']}/{remote_max}" if remote_max else str(s["active_lanes"])
        rows.append(
            f"{snap.machine[:20]:<20} {s['role']:<11} {state_str:<12} {active_str:<7} {s['blocked_lanes']:<8} {s['open_alerts']:<7} {detail}"
        )
    return "\n".join(rows)


def _coerce_bead_issue(item: BeadIssue | Mapping[str, Any], *, machine: str = "") -> BeadIssue:
    if isinstance(item, BeadIssue):
        return item
    return _bead_from_dict(item, machine=machine)


def _normalize_remote_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.lower()


def compute_beads_drift_report(
    host_snapshots: Mapping[str, Mapping[str, Any]],
    *,
    repo_filter: Sequence[str] = (),
) -> dict[str, Any]:
    """Compare per-host beads snapshots to detect stale open, metadata, and missing issues on shared repos."""
    filters = {f.strip() for f in repo_filter if f and f.strip()}
    host_names = sorted(host_snapshots.keys())

    repo_groups: dict[str, dict[str, Any]] = {}
    for host in host_names:
        snap = host_snapshots[host] or {}
        remotes_map = snap.get("remotes") if isinstance(snap.get("remotes"), Mapping) else {}
        host_repos: dict[str, dict[str, Any]] = {}

        def _ensure_host_repo(canon: str, repo_path: str = "") -> dict[str, Any]:
            remote_raw = ""
            if remotes_map:
                remote_raw = str(remotes_map.get(repo_path) or remotes_map.get(canon) or "")
            group_key = _normalize_remote_url(remote_raw) or canon
            grp = repo_groups.setdefault(
                group_key,
                {"repo": canon, "group_key": group_key, "hosts": {}},
            )
            entry = grp["hosts"].setdefault(
                host,
                {"repo": canon, "repo_path": repo_path, "issues": {}, "closed": {}},
            )
            if repo_path and not entry["repo_path"]:
                entry["repo_path"] = repo_path
            return entry

        for rp in snap.get("repo_paths") or []:
            rp_str = str(rp or "")
            canon = canonical_repo_name("", rp_str, machine=host)
            if not canon:
                continue
            if filters and canon not in filters and rp_str not in filters:
                continue
            _ensure_host_repo(canon, rp_str)

        for raw_issue in snap.get("issues") or []:
            issue = _coerce_bead_issue(raw_issue, machine=host)
            if not issue.id:
                continue
            canon = canonical_repo_name(issue.repo, issue.repo_path, issue.machine or host)
            if not canon:
                continue
            if filters and canon not in filters and issue.repo_path not in filters:
                continue
            entry = _ensure_host_repo(canon, issue.repo_path)
            entry["issues"][issue.id] = issue

        for ck, cv in _normalize_closed_map(snap.get("closed_issues"), machine=host).items():
            if ":" not in ck:
                continue
            canon, issue_id = ck.split(":", 1)
            if not canon or not issue_id:
                continue
            if filters and canon not in filters:
                continue
            matched = False
            for grp in repo_groups.values():
                if grp["repo"] == canon and host in grp["hosts"]:
                    grp["hosts"][host]["closed"][issue_id] = _fresher_timestamp(
                        grp["hosts"][host]["closed"].get(issue_id, ""),
                        cv,
                    )
                    matched = True
            if not matched:
                entry = _ensure_host_repo(canon)
                entry["closed"][issue_id] = _fresher_timestamp(entry["closed"].get(issue_id, ""), cv)

    repo_reports: list[dict[str, Any]] = []
    for group_key in sorted(repo_groups.keys()):
        grp = repo_groups[group_key]
        participating = grp["hosts"]
        if len(participating) < 2:
            continue

        all_issue_ids: set[str] = set()
        merged_closed: dict[str, str] = {}
        auth_open: dict[str, BeadIssue] = {}
        for h_entry in participating.values():
            for iid, issue in h_entry["issues"].items():
                all_issue_ids.add(iid)
                existing = auth_open.get(iid)
                auth_open[iid] = issue if existing is None else choose_authoritative_record(existing, issue)
            for iid, cts in h_entry["closed"].items():
                all_issue_ids.add(iid)
                merged_closed[iid] = _fresher_timestamp(merged_closed.get(iid, ""), cts)

        auth_state: dict[str, tuple[str, BeadIssue | None]] = {}
        for iid in all_issue_ids:
            winner = auth_open.get(iid)
            closed_ts = merged_closed.get(iid)
            if winner is None:
                auth_state[iid] = ("closed", None)
            elif winner.status.strip().lower() in EXCLUDED_STATUSES or _is_superseded_by_closed(winner, closed_ts):
                auth_state[iid] = ("closed", None)
            else:
                auth_state[iid] = ("open", winner)

        per_host_report: dict[str, dict[str, Any]] = {}
        repo_drifted = False
        for host in sorted(participating.keys()):
            h_entry = participating[host]
            h_issues: dict[str, BeadIssue] = h_entry["issues"]
            h_closed: dict[str, str] = h_entry["closed"]
            stale_open_ids: list[str] = []
            stale_meta_ids: list[str] = []
            missing_open_ids: list[str] = []

            for iid in sorted(all_issue_ids):
                kind, winner = auth_state[iid]
                local_issue = h_issues.get(iid)
                if kind == "closed":
                    if local_issue is not None:
                        stale_open_ids.append(iid)
                elif winner is not None:
                    if local_issue is None:
                        missing_open_ids.append(iid)
                    else:
                        local_ts = parse_iso_timestamp(local_issue.updated_at) or parse_iso_timestamp(local_issue.created_at)
                        winner_ts = parse_iso_timestamp(winner.updated_at) or parse_iso_timestamp(winner.created_at)
                        older = local_ts is not None and winner_ts is not None and local_ts < winner_ts
                        mismatch = (
                            local_issue.status.strip().lower() != winner.status.strip().lower()
                            or local_issue.priority != winner.priority
                        )
                        if older or mismatch:
                            stale_meta_ids.append(iid)

            sample_stale: list[str] = []
            for iid in stale_open_ids + stale_meta_ids + missing_open_ids:
                if iid not in sample_stale:
                    sample_stale.append(iid)
                if len(sample_stale) >= 5:
                    break

            if stale_open_ids or stale_meta_ids or missing_open_ids:
                repo_drifted = True

            per_host_report[host] = {
                "open_count": len(h_issues),
                "stale_open_count": len(stale_open_ids),
                "stale_metadata_count": len(stale_meta_ids),
                "missing_open_count": len(missing_open_ids),
                "sample_stale_ids": sample_stale,
            }

        repo_reports.append(
            {
                "repo": grp["repo"],
                "drifted": repo_drifted,
                "hosts": per_host_report,
            }
        )

    return {
        "hosts": host_names,
        "shared_repos": len(repo_reports),
        "drifted_repos": sum(1 for r in repo_reports if r["drifted"]),
        "total_stale_open": sum(
            h["stale_open_count"]
            for r in repo_reports
            for h in r["hosts"].values()
        ),
        "repos": repo_reports,
    }


def _run_remote_sync_beads(
    machine: str,
    *,
    dry_run: bool = False,
    pull: bool = True,
    push: bool = True,
    strategy: str | None = None,
    bootstrap: bool = False,
    repo_filter: Sequence[str] = (),
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = 60.0,
    remote_timeout_s: float | None = None,
) -> dict[str, Any]:
    argv = ["fleet", "sync-beads", "--local", "--json"]
    if dry_run:
        argv.append("--dry-run")
    if bootstrap:
        argv.append("--bootstrap")
    if pull and not push:
        argv.append("--pull-only")
    elif push and not pull:
        argv.append("--push-only")
    if strategy:
        argv.extend(["--strategy", strategy])
    for repo in repo_filter:
        argv.extend(["--repo", repo])

    eff_timeout = (
        float(remote_timeout_s)
        if remote_timeout_s is not None
        else max(float(timeout_s), 180.0 if not repo_filter else 45.0)
    )
    proc = run_remote_factory_ctl(
        machine,
        argv,
        hc_binary=hc_binary,
        remote_factory_bin=remote_factory_bin,
        timeout_s=eff_timeout,
        capture_output=True,
    )
    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                return payload
        except ValueError:
            pass
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"remote sync-beads exited {proc.returncode}").strip()
        return {"ok": False, "error": err, "repos": [], "synced": 0, "skipped_no_remote": 0, "failed": 1}
    return {"ok": False, "error": "invalid JSON from remote sync-beads", "repos": [], "synced": 0, "skipped_no_remote": 0, "failed": 1}


def _extract_host_sync_counts(res: Mapping[str, Any], host_name: str) -> dict[str, Any]:
    hosts_map = res.get("hosts")
    if isinstance(hosts_map, Mapping):
        if host_name in hosts_map and isinstance(hosts_map[host_name], Mapping):
            return dict(hosts_map[host_name])
        reported_host = str(res.get("host") or "").strip()
        if reported_host and reported_host in hosts_map and isinstance(hosts_map[reported_host], Mapping):
            return dict(hosts_map[reported_host])
        if len(hosts_map) == 1:
            only_entry = next(iter(hosts_map.values()))
            if isinstance(only_entry, Mapping):
                return dict(only_entry)
    if isinstance(res.get("summary"), Mapping):
        summary = res["summary"]
        failed = int(summary.get("failed_repos", summary.get("failed", 0)) or 0)
        out: dict[str, Any] = {
            "ok": bool(summary.get("ok", failed == 0)),
            "repos": list(res.get("repos") or []),
            "synced": int(summary.get("synced_repos", summary.get("synced", 0)) or 0),
            "would_sync": int(summary.get("would_sync", 0) or 0),
            "bootstrapped": int(summary.get("bootstrapped_repos", summary.get("bootstrapped", 0)) or 0),
            "would_bootstrap": int(summary.get("would_bootstrap_repos", summary.get("would_bootstrap", 0)) or 0),
            "skipped_no_remote": int(summary.get("skipped_no_remote", 0) or 0),
            "skipped_no_remote_dolt_ref": int(summary.get("skipped_no_remote_dolt_ref", 0) or 0),
            "failed": failed,
        }
        if "pushed" in summary or "pushed_repos" in summary:
            val = summary.get("pushed", summary.get("pushed_repos", 0))
            if isinstance(val, int) and not isinstance(val, bool):
                out["pushed"] = val
        if "push_skipped_noop" in summary:
            out["push_skipped_noop"] = int(summary.get("push_skipped_noop", 0) or 0)
        if isinstance(res.get("pushed_repos"), list):
            out["pushed_repos"] = list(res["pushed_repos"])
        return out
    return dict(res)


def _extract_host_pushed_repos(host_res: Mapping[str, Any]) -> tuple[bool, set[str]]:
    pushed_list = host_res.get("pushed_repos")
    if isinstance(pushed_list, list):
        return (
            True,
            {
                canonical_repo_name(str(item))
                for item in pushed_list
                if str(item or "").strip()
            },
        )
    repos_list = host_res.get("repos")
    if isinstance(repos_list, list) and repos_list:
        all_explicit = all(
            isinstance(entry, Mapping)
            and (
                isinstance(entry.get("pushed"), bool)
                or isinstance(entry.get("bootstrapped"), bool)
            )
            for entry in repos_list
        )
        if all_explicit:
            pushed_set: set[str] = set()
            for entry in repos_list:
                if bool(entry.get("pushed")) or bool(entry.get("bootstrapped")):
                    canon = canonical_repo_name(
                        str(entry.get("repo") or ""),
                        str(entry.get("repo_path") or ""),
                    )
                    if canon:
                        pushed_set.add(canon)
            return (True, pushed_set)
    return (False, set())


def sync_fleet_beads(
    cfg: FleetConfig,
    *,
    local_repos: Sequence[Path] | None = None,
    dry_run: bool = False,
    local_only: bool = False,
    pull: bool = True,
    push: bool = True,
    strategy: str | None = None,
    bootstrap: bool = False,
    repo_filter: Sequence[str] = (),
    machine_filter: Sequence[str] = (),
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    machines_override: Sequence[FleetMachine | str] | None = None,
    local_beads_fn: Callable[[Sequence[Path]], Mapping[str, Any]] | None = None,
    remote_snapshot_fn: Callable[[str], RemoteHostSnapshot] | None = None,
    local_sync_fn: Callable[..., Mapping[str, Any]] | None = None,
    remote_sync_fn: Callable[..., Mapping[str, Any]] | None = None,
    timeout_s: float = 60.0,
    remote_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Orchestrate localhost-first federated Dolt beads sync and drift reporting across `hc` workers."""
    local_host = cfg.resolved_host_name()
    repos = list(local_repos) if local_repos is not None else discover_local_bead_repos()

    target_machines: list[FleetMachine] = []
    if not local_only and not (cfg.role == "standalone" and machines_override is None):
        if machines_override is not None:
            target_machines = [
                m if isinstance(m, FleetMachine) else FleetMachine(name=str(m), state="connected")
                for m in machines_override
            ]
        else:
            target_machines = discover_hc_machines(cfg=cfg, hc_binary=hc_binary)
        m_filters = {m.strip() for m in machine_filter if m and m.strip()}
        if m_filters:
            target_machines = [m for m in target_machines if m.name in m_filters]

    host_snapshots: dict[str, Mapping[str, Any]] = {}
    if target_machines:
        host_snapshots[local_host] = dict((local_beads_fn or collect_local_beads)(repos))

    hosts_out: dict[str, dict[str, Any]] = {}
    offline_machines: list[str] = []
    connected_machines: list[str] = []

    for m in target_machines:
        if not m.connected:
            offline_machines.append(m.name)
            hosts_out[m.name] = {
                "ok": False,
                "state": m.state,
                "error": m.why or m.state,
                "repos": [],
                "synced": 0,
                "would_sync": 0,
                "bootstrapped": 0,
                "would_bootstrap": 0,
                "skipped_no_remote": 0,
                "skipped_no_remote_dolt_ref": 0,
                "failed": 0,
            }
            continue
        try:
            if remote_snapshot_fn is not None:
                snap = remote_snapshot_fn(m.name)
            else:
                payload = run_remote_factory_json(
                    m.name,
                    ["fleet", "snapshot", "--json"],
                    hc_binary=hc_binary,
                    remote_factory_bin=remote_factory_bin,
                    timeout_s=cfg.poll_timeout_s,
                )
                snap = deserialize_remote_snapshot(m.name, payload, state=m.state)
        except Exception as exc:
            offline_machines.append(m.name)
            hosts_out[m.name] = {
                "ok": False,
                "state": m.state,
                "error": str(exc),
                "repos": [],
                "synced": 0,
                "would_sync": 0,
                "bootstrapped": 0,
                "would_bootstrap": 0,
                "skipped_no_remote": 0,
                "skipped_no_remote_dolt_ref": 0,
                "failed": 0,
            }
            continue

        if not snap.ok:
            offline_machines.append(m.name)
            hosts_out[m.name] = {
                "ok": False,
                "state": snap.state,
                "error": snap.error or snap.state,
                "repos": [],
                "synced": 0,
                "would_sync": 0,
                "bootstrapped": 0,
                "would_bootstrap": 0,
                "skipped_no_remote": 0,
                "skipped_no_remote_dolt_ref": 0,
                "failed": 0,
            }
            continue

        host_snapshots[m.name] = snap.beads_snapshot
        connected_machines.append(m.name)

    drift = compute_beads_drift_report(host_snapshots, repo_filter=repo_filter)
    do_local_sync = local_sync_fn or sync_local_beads_repos
    do_remote_sync = remote_sync_fn or _run_remote_sync_beads

    local_sync_kwargs: dict[str, Any] = {
        "pull": pull,
        "push": push,
        "dry_run": dry_run,
        "strategy": strategy,
        "repo_filter": repo_filter,
        "timeout": timeout_s,
    }
    if bootstrap:
        local_sync_kwargs["bootstrap"] = True
    local_sync_res = dict(do_local_sync(repos, **local_sync_kwargs))
    local_sync_res.setdefault("ok", int(local_sync_res.get("failed", 0)) == 0)
    hosts_out[local_host] = local_sync_res

    def _host_can_participate_in_converge(res: Mapping[str, Any]) -> bool:
        if res.get("error"):
            return False
        if res.get("ok", True) and int(res.get("failed", 0)) == 0:
            return True
        if int(res.get("synced", 0)) > 0:
            return True
        pushed = res.get("pushed_repos")
        return isinstance(pushed, list) and bool(pushed)

    def _host_failed_repos(res: Mapping[str, Any]) -> set[str]:
        failed_set: set[str] = set()
        for item in res.get("repos") or []:
            if isinstance(item, Mapping) and item.get("ok") is False:
                rname = str(item.get("repo") or "").strip()
                if rname:
                    failed_set.add(rname)
                    failed_set.add(canonical_repo_name(rname))
        return failed_set

    participating_hosts: list[str] = []
    if _host_can_participate_in_converge(local_sync_res):
        participating_hosts.append(local_host)

    eff_remote_timeout = (
        float(remote_timeout_s)
        if remote_timeout_s is not None
        else max(float(timeout_s), 180.0 if not repo_filter else 45.0)
    )
    for machine in connected_machines:
        try:
            remote_sync_kwargs: dict[str, Any] = {
                "dry_run": dry_run,
                "pull": pull,
                "push": push,
                "strategy": strategy,
                "repo_filter": repo_filter,
                "hc_binary": hc_binary,
                "remote_factory_bin": remote_factory_bin,
                "timeout_s": eff_remote_timeout,
            }
            if bootstrap:
                remote_sync_kwargs["bootstrap"] = True
            if do_remote_sync is _run_remote_sync_beads:
                remote_sync_kwargs["remote_timeout_s"] = eff_remote_timeout
            raw_res = do_remote_sync(machine, **remote_sync_kwargs)
            host_res = _extract_host_sync_counts(raw_res, machine)
            host_res.setdefault("ok", int(host_res.get("failed", 0)) == 0 and not host_res.get("error"))
        except Exception as exc:
            host_res = {
                "ok": False,
                "error": str(exc),
                "repos": [],
                "synced": 0,
                "would_sync": 0,
                "bootstrapped": 0,
                "would_bootstrap": 0,
                "skipped_no_remote": 0,
                "skipped_no_remote_dolt_ref": 0,
                "failed": 1,
            }
        hosts_out[machine] = host_res
        if _host_can_participate_in_converge(host_res):
            participating_hosts.append(machine)

    if not dry_run and pull and push and len(participating_hosts) >= 2:
        allowed_raw = {r.strip() for r in repo_filter if r and r.strip()}
        allowed_canon = {canonical_repo_name(r) for r in allowed_raw}
        pushed_by_host: dict[str, tuple[bool, set[str]]] = {
            h: _extract_host_pushed_repos(hosts_out.get(h) or {})
            for h in participating_hosts
        }
        failed_by_host: dict[str, set[str]] = {
            h: _host_failed_repos(hosts_out.get(h) or {})
            for h in participating_hosts
        }
        for idx, host_name in enumerate(participating_hosts[:-1]):
            later_hosts = participating_hosts[idx + 1 :]
            host_failed = failed_by_host.get(host_name, set())
            conv_filter: Sequence[str] = repo_filter
            if not bootstrap and all(pushed_by_host[h][0] for h in later_hosts):
                union_pushed: set[str] = set()
                for h in later_hosts:
                    union_pushed.update(pushed_by_host[h][1])
                if allowed_raw:
                    eligible = sorted(r for r in union_pushed if r in allowed_canon or r in allowed_raw)
                else:
                    eligible = sorted(union_pushed)
                needed_repos = [
                    r for r in eligible if r not in host_failed and canonical_repo_name(r) not in host_failed
                ]
                if not needed_repos:
                    skip_reason_conv = "all_pushed_failed_on_host" if eligible else "no_remote_pushes"
                    hosts_out[host_name]["converge_pull"] = {
                        "ok": True,
                        "skipped": True,
                        "reason": skip_reason_conv,
                        "synced": 0,
                        "failed": 0,
                        "repos": [],
                    }
                    continue
                conv_filter = needed_repos
            elif host_failed and not conv_filter:
                ok_repos = [
                    str(item.get("repo") or "").strip()
                    for item in (hosts_out[host_name].get("repos") or [])
                    if isinstance(item, Mapping)
                    and item.get("ok") is not False
                    and str(item.get("repo") or "").strip()
                ]
                if ok_repos:
                    conv_filter = ok_repos
            if host_name == local_host:
                conv_local_kwargs: dict[str, Any] = {
                    "pull": True,
                    "push": False,
                    "dry_run": False,
                    "strategy": strategy,
                    "repo_filter": conv_filter,
                    "timeout": timeout_s,
                }
                if bootstrap:
                    conv_local_kwargs["bootstrap"] = True
                conv_res = dict(do_local_sync(repos, **conv_local_kwargs))
            else:
                try:
                    conv_remote_timeout = (
                        float(remote_timeout_s)
                        if remote_timeout_s is not None
                        else max(float(timeout_s), 180.0 if not conv_filter else 45.0)
                    )
                    conv_remote_kwargs: dict[str, Any] = {
                        "dry_run": False,
                        "pull": True,
                        "push": False,
                        "strategy": strategy,
                        "repo_filter": conv_filter,
                        "hc_binary": hc_binary,
                        "remote_factory_bin": remote_factory_bin,
                        "timeout_s": conv_remote_timeout,
                    }
                    if bootstrap:
                        conv_remote_kwargs["bootstrap"] = True
                    if do_remote_sync is _run_remote_sync_beads:
                        conv_remote_kwargs["remote_timeout_s"] = conv_remote_timeout
                    raw_conv = do_remote_sync(host_name, **conv_remote_kwargs)
                    conv_res = _extract_host_sync_counts(raw_conv, host_name)
                except Exception as exc:
                    conv_res = {"ok": False, "error": str(exc), "failed": 1}
            hosts_out[host_name]["converge_pull"] = conv_res
            conv_failed = int(conv_res.get("failed", 0))
            if conv_failed > 0 or not conv_res.get("ok", True):
                hosts_out[host_name]["failed"] = int(hosts_out[host_name].get("failed", 0)) + max(1, conv_failed)
                hosts_out[host_name]["ok"] = False

    synced_repos = 0
    pushed_repos_count = 0
    push_skipped_noop = 0
    bootstrapped_repos = 0
    would_bootstrap_repos = 0
    skipped_no_remote = 0
    skipped_no_remote_dolt_ref = 0
    failed_repos = 0
    any_connected_error = False
    for h_name, h_res in hosts_out.items():
        if h_name in offline_machines:
            continue
        synced_repos += int(h_res.get("synced", 0))
        if isinstance(h_res.get("pushed"), int) and not isinstance(h_res.get("pushed"), bool):
            pushed_repos_count += h_res["pushed"]
        elif isinstance(h_res.get("pushed_repos"), list):
            pushed_repos_count += len(h_res["pushed_repos"])
        push_skipped_noop += int(h_res.get("push_skipped_noop", 0) or 0)
        bootstrapped_repos += int(h_res.get("bootstrapped", 0))
        would_bootstrap_repos += int(h_res.get("would_bootstrap", 0))
        skipped_no_remote += int(h_res.get("skipped_no_remote", 0))
        skipped_no_remote_dolt_ref += int(h_res.get("skipped_no_remote_dolt_ref", 0))
        failed_repos += int(h_res.get("failed", 0))
        if not h_res.get("ok", True):
            any_connected_error = True

    return {
        "dry_run": dry_run,
        "local_only": local_only,
        "bootstrap": bootstrap,
        "host": local_host,
        "role": cfg.role,
        "drift": drift,
        "hosts": hosts_out,
        "offline_machines": offline_machines,
        "summary": {
            "ok": failed_repos == 0 and not any_connected_error,
            "synced_repos": synced_repos,
            "pushed_repos": pushed_repos_count,
            "push_skipped_noop": push_skipped_noop,
            "bootstrapped_repos": bootstrapped_repos,
            "would_bootstrap_repos": would_bootstrap_repos,
            "skipped_no_remote": skipped_no_remote,
            "skipped_no_remote_dolt_ref": skipped_no_remote_dolt_ref,
            "failed_repos": failed_repos,
            "drifted_repos": int(drift.get("drifted_repos", 0)),
            "total_stale_open": int(drift.get("total_stale_open", 0)),
        },
    }


def format_fleet_sync_beads_text(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable summary of federated Dolt drift and sync results."""
    summary = report.get("summary") or {}
    drift = report.get("drift") or {}
    mode = "DRY-RUN" if report.get("dry_run") else "SYNC"
    extra_summary: list[str] = []
    if summary.get("pushed_repos"):
        extra_summary.append(f"pushed={summary['pushed_repos']}")
    if summary.get("push_skipped_noop"):
        extra_summary.append(f"push_skipped={summary['push_skipped_noop']}")
    if summary.get("bootstrapped_repos"):
        extra_summary.append(f"bootstrapped={summary['bootstrapped_repos']}")
    if summary.get("would_bootstrap_repos"):
        extra_summary.append(f"would_bootstrap={summary['would_bootstrap_repos']}")
    if summary.get("skipped_no_remote_dolt_ref"):
        extra_summary.append(f"no_dolt_ref={summary['skipped_no_remote_dolt_ref']}")
    extra_suffix = (" " + " ".join(extra_summary)) if extra_summary else ""
    lines = [
        f"Fleet Beads {mode} ({report.get('host', 'local')} / {report.get('role', 'standalone')}): "
        f"ok={summary.get('ok', False)} synced={summary.get('synced_repos', 0)} "
        f"skipped={summary.get('skipped_no_remote', 0)} failed={summary.get('failed_repos', 0)}{extra_suffix} "
        f"drifted_repos={summary.get('drifted_repos', 0)} stale_open={summary.get('total_stale_open', 0)}"
    ]
    offline = report.get("offline_machines") or []
    if offline:
        lines.append(f"Offline machines: {', '.join(str(m) for m in offline)}")

    for repo_info in drift.get("repos") or []:
        if not repo_info.get("drifted"):
            continue
        host_parts: list[str] = []
        for h_name, h_stats in sorted((repo_info.get("hosts") or {}).items()):
            host_parts.append(
                f"{h_name}(open={h_stats.get('open_count', 0)}, stale_open={h_stats.get('stale_open_count', 0)}, "
                f"stale_meta={h_stats.get('stale_metadata_count', 0)}, missing={h_stats.get('missing_open_count', 0)})"
            )
        lines.append(f"  DRIFT {repo_info.get('repo')}: " + ", ".join(host_parts))

    for h_name, h_res in sorted((report.get("hosts") or {}).items()):
        if h_name in offline:
            lines.append(f"  {h_name}: offline ({h_res.get('error', 'unreachable')})")
            continue
        host_extra: list[str] = []
        if h_res.get("bootstrapped"):
            host_extra.append(f"bootstrapped={h_res['bootstrapped']}")
        if h_res.get("would_bootstrap"):
            host_extra.append(f"would_bootstrap={h_res['would_bootstrap']}")
        if h_res.get("skipped_no_remote_dolt_ref"):
            host_extra.append(f"no_dolt_ref={h_res['skipped_no_remote_dolt_ref']}")
        host_suffix = (" " + " ".join(host_extra)) if host_extra else ""
        lines.append(
            f"  {h_name}: ok={h_res.get('ok', True)} synced={h_res.get('synced', 0)} "
            f"would_sync={h_res.get('would_sync', 0)} skipped={h_res.get('skipped_no_remote', 0)} "
            f"failed={h_res.get('failed', 0)}{host_suffix}"
        )
        for repo_res in h_res.get("repos") or []:
            if not isinstance(repo_res, Mapping):
                continue
            r_status = str(repo_res.get("status") or "")
            if r_status not in ("bootstrapped", "would_bootstrap", "skipped_no_remote_dolt_ref", "error"):
                continue
            raw_detail = str(repo_res.get("error") or repo_res.get("note") or repo_res.get("hint") or "").strip()
            detail = summarize_bd_error(raw_detail) if repo_res.get("error") else raw_detail
            detail_suffix = f" ({detail})" if detail else ""
            lines.append(f"    {h_name}:{repo_res.get('repo', '?')}: {r_status}{detail_suffix}")
    return "\n".join(lines)


NO_FOLDING_DOTFILES_PACKAGES: tuple[str, ...] = ("agy", "factory", "herdr-app", "rbw", "pi")
DEFAULT_DOTFILES_PACKAGES: tuple[str, ...] = (
    "agy",
    "factory",
    "herdr-app",
    "rbw",
    "openclaude",
    "claude-skills",
    "git",
    "zshrc",
    "pi",
    "kimi",
    "codex-skills",
)
CORE_DOTFILES_PACKAGES: tuple[str, ...] = ("agy", "factory")
_DOTFILES_IGNORE_NAMES: frozenset[str] = frozenset({"__pycache__", ".stow-local-ignore", "README.md", "install.py"})


def _non_interactive_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _local_dotfiles_head_sha(home: Path | None = None) -> str:
    repo = ((home or Path.home()).expanduser() / "dotfiles")
    if not repo.is_dir():
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            env=_non_interactive_git_env(),
            timeout=3.0,
            check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _resolve_dotfiles_default_branch(repo_path: Path) -> str:
    git_env = _non_interactive_git_env()
    res = subprocess.run(
        ["git", "-C", str(repo_path), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=10.0,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().removeprefix("origin/")
    for cand in ("main", "master"):
        chk = subprocess.run(
            ["git", "-C", str(repo_path), "show-ref", "--verify", "--quiet", f"refs/heads/{cand}"],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=10.0,
            check=False,
        )
        if chk.returncode == 0:
            return cand
    return "main"


def _package_links_into_home(pkg_dir: Path, target_home: Path) -> bool:
    """Return True if any symlink under target_home resolves inside pkg_dir."""
    try:
        pkg_resolved = pkg_dir.resolve()
    except OSError:
        return False
    for root, dirs, files in os.walk(pkg_dir):
        dirs[:] = [d for d in dirs if d not in _DOTFILES_IGNORE_NAMES]
        rel_root = Path(root).relative_to(pkg_dir)
        for name in (*dirs, *files):
            if name in _DOTFILES_IGNORE_NAMES:
                continue
            rel = rel_root / name
            cur = target_home
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    try:
                        if cur.resolve().is_relative_to(pkg_resolved):
                            return True
                    except OSError:
                        pass
                    break
    return False


def _detect_dotfiles_packages(
    repo_path: Path,
    target_home: Path,
    *,
    requested: Sequence[str] = (),
    include_all: bool = False,
) -> list[str]:
    if requested:
        return [p for p in dict.fromkeys(p.strip() for p in requested if p and p.strip()) if (repo_path / p).is_dir()]
    if include_all:
        candidates = [*DEFAULT_DOTFILES_PACKAGES, "codex", "hermes"]
        return [p for p in dict.fromkeys(candidates) if (repo_path / p).is_dir()]

    selected: list[str] = []
    for pkg in (*CORE_DOTFILES_PACKAGES, *DEFAULT_DOTFILES_PACKAGES):
        if pkg == "pi":
            continue
        pkg_dir = repo_path / pkg
        if not pkg_dir.is_dir():
            continue
        if pkg in CORE_DOTFILES_PACKAGES or _package_links_into_home(pkg_dir, target_home):
            if pkg not in selected:
                selected.append(pkg)
    return selected


def _ensure_factory_systemd_units(
    home: Path,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Enable and start role-appropriate Factory systemd user units when configured."""
    fleet_path = home / ".config" / "factory" / "fleet.json"
    if not fleet_path.is_file():
        return {"services": {}, "linger": None, "warnings": []}
    try:
        raw_cfg = json.loads(fleet_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"services": {}, "linger": None, "warnings": ["unable to parse fleet.json"]}
    role = str(raw_cfg.get("role") or "").strip().lower() if isinstance(raw_cfg, dict) else ""
    if role not in ("master", "worker"):
        return {"services": {}, "linger": None, "warnings": []}

    unit_dir = home / ".config" / "systemd" / "user"
    candidates = ["factory-watch.service"]
    if role == "master":
        candidates.append("factory-hq-space.service")
        candidates.append("factory-schedules.timer")
        candidates.append("factory-portfolio-sync.timer")
        env_file = home / ".config" / "factory" / ".env"
        if env_file.is_file() and not env_file.is_symlink():
            try:
                env_txt = env_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                env_txt = ""
            if any(
                k in env_txt
                for k in ("NICHE_FINDER_FACTORY_HEADROOM_TOKEN=", "NICHE_FINDER_FACTORY_TOKEN=")
            ):
                candidates.append("factory-api.service")
    elif role == "worker":
        candidates.append("factory-worker-space.service")
    units = [u for u in candidates if (unit_dir / u).exists()]
    if not units:
        return {"services": {}, "linger": None, "warnings": []}

    if shutil.which("systemctl") is None:
        return {
            "services": {u: "skipped_no_systemctl" for u in units},
            "linger": None,
            "warnings": [],
        }

    warnings: list[str] = []
    services: dict[str, str] = {}
    unit_timeout = max(15.0, float(timeout_s))
    try:
        reload_proc = subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            capture_output=True,
            text=True,
            timeout=unit_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "services": {u: "skipped_systemd_unavailable" for u in units},
            "linger": None,
            "warnings": [f"systemctl --user daemon-reload unavailable: {exc}"],
        }
    if reload_proc.returncode != 0:
        err = (reload_proc.stderr or reload_proc.stdout or "daemon-reload failed").strip()
        return {
            "services": {u: "skipped_systemd_unavailable" for u in units},
            "linger": None,
            "warnings": [f"systemctl --user unavailable: {err}"],
        }

    for unit in units:
        try:
            en_proc = subprocess.run(
                ["systemctl", "--user", "is-enabled", unit],
                capture_output=True,
                text=True,
                timeout=unit_timeout,
                check=False,
            )
            en_state = (en_proc.stdout or "").strip().lower()
            is_enabled = en_proc.returncode == 0 and en_state in ("enabled", "enabled-runtime", "static", "alias")

            act_proc = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=unit_timeout,
                check=False,
            )
            is_active = act_proc.returncode == 0 and (act_proc.stdout or "").strip().lower() == "active"

            if is_enabled and is_active:
                services[unit] = "already_active"
                continue
            if not is_enabled and is_active:
                cmd = ["systemctl", "--user", "enable", unit]
                done_state = "enabled"
            elif not is_enabled and not is_active:
                cmd = ["systemctl", "--user", "enable", "--now", unit]
                done_state = "enabled_started"
            else:
                cmd = ["systemctl", "--user", "start", unit]
                done_state = "started"

            act = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(20.0, unit_timeout),
                check=False,
            )
            if act.returncode == 0:
                services[unit] = done_state
            else:
                msg = (act.stderr or act.stdout or f"exit {act.returncode}").strip()
                services[unit] = f"error:{msg}"
                warnings.append(f"{unit}: {msg}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            services[unit] = f"error:{exc}"
            warnings.append(f"{unit}: {exc}")

    linger: bool | None = None
    if shutil.which("loginctl") is not None:
        try:
            user = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name
        except Exception:
            user = ""
        if user:
            try:
                l_proc = subprocess.run(
                    ["loginctl", "show-user", user, "-p", "Linger", "--value"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
                if l_proc.returncode == 0:
                    linger = (l_proc.stdout or "").strip().lower() == "yes"
                    if not linger:
                        warnings.append(
                            f"Linger disabled for {user}; run `loginctl enable-linger {user}` for reboot persistence"
                        )
            except (OSError, subprocess.TimeoutExpired):
                pass

    return {"services": services, "linger": linger, "warnings": warnings}


def sync_local_dotfiles(
    *,
    repo_dir: Path | None = None,
    target_home: Path | None = None,
    packages: Sequence[str] = (),
    include_all: bool = False,
    pull: bool = True,
    dry_run: bool = False,
    ensure_services: bool = True,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Pull ~/dotfiles (when clean on default branch) and safely re-apply stowed packages locally."""
    home = (target_home or Path.home()).expanduser().resolve()
    repo = (repo_dir or (home / "dotfiles")).expanduser().resolve()

    if not repo.is_dir() or not (repo / ".git").exists():
        return {
            "ok": False,
            "repo": str(repo),
            "error": f"dotfiles git repository not found at {repo}",
            "pulled": False,
            "dirty": False,
            "applied": [],
            "would_apply": [],
            "conflicts": [],
            "failed": 1,
        }

    git_env = _non_interactive_git_env()
    status_res = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=timeout_s,
        check=False,
    )
    dirty = bool((status_res.stdout or "").strip()) if status_res.returncode == 0 else False

    branch_res = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=timeout_s,
        check=False,
    )
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "HEAD"
    default_branch = _resolve_dotfiles_default_branch(repo)
    head_before_res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=timeout_s,
        check=False,
    )
    head_before = head_before_res.stdout.strip() if head_before_res.returncode == 0 else ""

    pulled = False
    pull_skipped = ""
    pull_error = ""
    if pull:
        if dirty:
            pull_skipped = "dirty_worktree"
            if not dry_run:
                return {
                    "ok": False,
                    "repo": str(repo),
                    "branch": branch,
                    "dirty": True,
                    "pulled": False,
                    "pull_skipped": pull_skipped,
                    "error": "dirty dotfiles worktree; commit or pass --no-pull before syncing",
                    "applied": [],
                    "would_apply": [],
                    "conflicts": [],
                    "failed": 1,
                }
        elif branch != default_branch:
            pull_skipped = f"on_branch:{branch}"
        elif dry_run:
            pull_skipped = "dry_run"
        else:
            from .git_freshness import repo_git_lock

            with repo_git_lock(repo, blocking=True, timeout_s=min(15.0, float(timeout_s))) as locked:
                if not locked:
                    return {
                        "ok": False,
                        "repo": str(repo),
                        "branch": branch,
                        "dirty": False,
                        "pulled": False,
                        "error": "dotfiles git lock is held by another operation",
                        "applied": [],
                        "would_apply": [],
                        "conflicts": [],
                        "failed": 1,
                    }
                pull_res = subprocess.run(
                    ["git", "-C", str(repo), "pull", "--ff-only", "origin", default_branch],
                    capture_output=True,
                    text=True,
                    env=git_env,
                    timeout=timeout_s,
                    check=False,
                )
            if pull_res.returncode != 0:
                pull_error = (pull_res.stderr or pull_res.stdout or f"git pull exited {pull_res.returncode}").strip()
                return {
                    "ok": False,
                    "repo": str(repo),
                    "branch": branch,
                    "dirty": False,
                    "pulled": False,
                    "error": pull_error,
                    "applied": [],
                    "would_apply": [],
                    "conflicts": [],
                    "failed": 1,
                }
            pulled = "already up to date" not in (pull_res.stdout or "").lower()

    head_res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env,
        timeout=timeout_s,
        check=False,
    )
    head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""

    target_packages = _detect_dotfiles_packages(
        repo,
        home,
        requested=packages,
        include_all=include_all,
    )
    applied: list[str] = []
    would_apply: list[str] = []
    conflicts: list[dict[str, str]] = []
    skipped_tools: list[str] = []
    env = {**os.environ, "HOME": str(home)}

    for pkg in target_packages:
        if pkg in ("codex", "hermes"):
            installer = repo / pkg / "install.py"
            if not installer.is_file():
                skipped_tools.append(pkg)
                continue
            base_cmd = [sys.executable, str(installer)]
            base_cmd += ["--target", str(home)] if pkg == "codex" else ["--home", str(home / ".hermes")]
            base_cmd.append("--skip-plugins")
            sim_proc = subprocess.run(
                [*base_cmd, "--check"],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if sim_proc.returncode != 0:
                conflicts.append(
                    {
                        "package": pkg,
                        "error": (sim_proc.stderr or sim_proc.stdout or f"{pkg}/install.py --check failed").strip(),
                    }
                )
                continue
            if dry_run:
                would_apply.append(pkg)
                continue
            run_proc = subprocess.run(
                base_cmd,
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if run_proc.returncode != 0:
                conflicts.append(
                    {
                        "package": pkg,
                        "error": (run_proc.stderr or run_proc.stdout or f"{pkg}/install.py failed").strip(),
                    }
                )
                continue
            applied.append(pkg)
            continue

        if shutil.which("stow") is None:
            conflicts.append({"package": pkg, "error": "stow executable not found in PATH"})
            continue

        stow_flags = ["--no-folding"] if pkg in NO_FOLDING_DOTFILES_PACKAGES else []
        sim_cmd = ["stow", "--simulate", *stow_flags, "--dir", str(repo), "--target", str(home), pkg]
        sim_proc = subprocess.run(
            sim_cmd,
            cwd=str(home),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if sim_proc.returncode != 0:
            conflicts.append(
                {
                    "package": pkg,
                    "error": (sim_proc.stderr or sim_proc.stdout or f"stow --simulate failed for {pkg}").strip(),
                }
            )
            continue
        if dry_run:
            if pkg == "agy":
                installer = repo / "agy" / "install.py"
                if installer.is_file():
                    cfg_proc = subprocess.run(
                        [sys.executable, str(installer), "--target", str(home), "--check"],
                        cwd=str(repo),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                    if cfg_proc.returncode != 0:
                        conflicts.append(
                            {
                                "package": pkg,
                                "error": (cfg_proc.stderr or cfg_proc.stdout or "agy/install.py --check failed").strip(),
                            }
                        )
                        continue
            would_apply.append(pkg)
            continue
        apply_cmd = ["stow", "-R", *stow_flags, "--dir", str(repo), "--target", str(home), pkg]
        apply_proc = subprocess.run(
            apply_cmd,
            cwd=str(home),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if apply_proc.returncode != 0:
            conflicts.append(
                {
                    "package": pkg,
                    "error": (apply_proc.stderr or apply_proc.stdout or f"stow -R failed for {pkg}").strip(),
                }
            )
            continue
        if pkg == "agy":
            installer = repo / "agy" / "install.py"
            if installer.is_file():
                cfg_proc = subprocess.run(
                    [sys.executable, str(installer), "--target", str(home)],
                    cwd=str(repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if cfg_proc.returncode != 0:
                    conflicts.append(
                        {
                            "package": pkg,
                            "error": (cfg_proc.stderr or cfg_proc.stdout or "agy/install.py failed").strip(),
                        }
                    )
                    continue
        applied.append(pkg)

    svc_info = (
        _ensure_factory_systemd_units(home, timeout_s=min(20.0, float(timeout_s)))
        if (not dry_run and ensure_services)
        else {"services": {}, "linger": None, "warnings": []}
    )
    services_need_restart: list[str] = []
    warnings_out = list(svc_info["warnings"])
    if not dry_run and head_before and head_sha and head_before != head_sha:
        diff_res = subprocess.run(
            ["git", "-C", str(repo), "diff", "--name-only", f"{head_before}..{head_sha}"],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=timeout_s,
            check=False,
        )
        if diff_res.returncode == 0:
            changed_files = [
                line.strip()
                for line in (diff_res.stdout or "").splitlines()
                if line.strip()
            ]
            factory_code_changed = any(
                path.startswith("factory/.config/factory/")
                or path == "factory/.local/bin/factory-ctl"
                for path in changed_files
            )
            if factory_code_changed:
                svc_map = svc_info["services"] or {}
                services_need_restart = [
                    unit
                    for unit in ("factory-watch.service", "factory-api.service")
                    if svc_map.get(unit) == "already_active"
                ]
                if services_need_restart:
                    warnings_out.append(
                        f"factory code updated ({head_before[:7]}..{head_sha[:7]}) "
                        f"while {', '.join(services_need_restart)} remained already_active; "
                        f"restart to load new code"
                    )
    failed = len(conflicts)
    return {
        "ok": failed == 0,
        "repo": str(repo),
        "branch": branch,
        "head_sha": head_sha,
        "dirty": dirty,
        "pulled": pulled,
        "pull_skipped": pull_skipped,
        "packages": target_packages,
        "applied": applied,
        "would_apply": would_apply,
        "skipped": skipped_tools,
        "conflicts": conflicts,
        "services": svc_info["services"],
        "services_need_restart": services_need_restart,
        "linger": svc_info["linger"],
        "warnings": warnings_out,
        "failed": failed,
    }


def _run_remote_sync_dotfiles(
    machine: str,
    *,
    dry_run: bool = False,
    pull: bool = True,
    packages: Sequence[str] = (),
    include_all: bool = False,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    argv = ["fleet", "sync-dotfiles", "--local", "--json"]
    if dry_run:
        argv.append("--dry-run")
    if not pull:
        argv.append("--no-pull")
    if include_all:
        argv.append("--all")
    for pkg in packages:
        argv.extend(["--package", pkg])

    proc = run_remote_factory_ctl(
        machine,
        argv,
        hc_binary=hc_binary,
        remote_factory_bin=remote_factory_bin,
        timeout_s=timeout_s,
        capture_output=True,
    )
    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict):
                return payload
        except ValueError:
            pass

    err_text = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode == 2 and "sync-dotfiles" in err_text and pull and not dry_run:
        # Bootstrap remote host that has not pulled the sync-dotfiles subcommand yet.
        bootstrap_argv = [
            resolve_hc_binary(hc_binary),
            "exec",
            "--on",
            machine,
            "--timeout",
            str(max(1, min(600, int(round(timeout_s))))),
            "--",
            "sh",
            "-c",
            (
                'PATH="$HOME/.local/bin:$HOME/.gemini/antigravity-cli/bin:$PATH"; export PATH; '
                'GIT_TERMINAL_PROMPT=0; GIT_OPTIONAL_LOCKS=0; export GIT_TERMINAL_PROMPT GIT_OPTIONAL_LOCKS; '
                'REPO="${DOTFILES_DIR:-$HOME/dotfiles}"; '
                'if [ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]; then '
                'echo "dirty dotfiles worktree on remote host" >&2; exit 3; fi; '
                'BRANCH="$(git -C "$REPO" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed "s|^origin/||")"; '
                'if [ -z "$BRANCH" ]; then BRANCH="main"; fi; '
                'git -C "$REPO" pull --ff-only origin "$BRANCH" >&2 && '
                'exec "$REPO/factory/.local/bin/factory-ctl" "$@"'
            ),
            "_",
            "fleet",
            "sync-dotfiles",
            "--local",
            "--no-pull",
            "--json",
            *(["--all"] if include_all else []),
            *[arg for pkg in packages for arg in ("--package", pkg)],
        ]
        boot_proc = subprocess.run(
            bootstrap_argv,
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout_s) + 5.0),
            check=False,
        )
        boot_out = (boot_proc.stdout or "").strip()
        if boot_out:
            try:
                payload = json.loads(boot_out)
                if isinstance(payload, dict):
                    return payload
            except ValueError:
                idx = boot_out.find("{")
                if idx != -1:
                    try:
                        payload = json.loads(boot_out[idx:])
                        if isinstance(payload, dict):
                            return payload
                    except ValueError:
                        pass
        err_text = (boot_proc.stderr or boot_proc.stdout or err_text or f"bootstrap exited {boot_proc.returncode}").strip()

    return {
        "ok": False,
        "error": err_text or f"remote sync-dotfiles exited {proc.returncode}",
        "applied": [],
        "would_apply": [],
        "conflicts": [],
        "failed": 1,
    }


def sync_fleet_dotfiles(
    cfg: FleetConfig,
    *,
    repo_dir: Path | None = None,
    target_home: Path | None = None,
    packages: Sequence[str] = (),
    include_all: bool = False,
    pull: bool = True,
    dry_run: bool = False,
    local_only: bool = False,
    machine_filter: Sequence[str] = (),
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    machines_override: Sequence[FleetMachine | str] | None = None,
    local_sync_fn: Callable[..., Mapping[str, Any]] | None = None,
    remote_sync_fn: Callable[..., Mapping[str, Any]] | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Pull and apply dotfiles locally and across connected `hc` fleet machines."""
    local_host = cfg.resolved_host_name()
    do_local = local_sync_fn or sync_local_dotfiles
    do_remote = remote_sync_fn or _run_remote_sync_dotfiles

    local_res = dict(
        do_local(
            repo_dir=repo_dir,
            target_home=target_home,
            packages=packages,
            include_all=include_all,
            pull=pull,
            dry_run=dry_run,
            timeout_s=timeout_s,
        )
    )
    local_res.setdefault("ok", int(local_res.get("failed", 0) or 0) == 0)

    hosts_out: dict[str, dict[str, Any]] = {local_host: local_res}
    offline_machines: list[str] = []

    target_machines: list[FleetMachine] = []
    if not local_only and not (cfg.role == "standalone" and machines_override is None):
        if machines_override is not None:
            target_machines = [
                m if isinstance(m, FleetMachine) else FleetMachine(name=str(m), state="connected")
                for m in machines_override
            ]
        else:
            target_machines = discover_hc_machines(cfg=cfg, hc_binary=hc_binary)
        m_filters = {m.strip() for m in machine_filter if m and m.strip()}
        if m_filters:
            target_machines = [m for m in target_machines if m.name in m_filters]

    for m in target_machines:
        if not m.connected:
            offline_machines.append(m.name)
            hosts_out[m.name] = {
                "ok": False,
                "state": m.state,
                "error": m.why or m.state,
                "applied": [],
                "would_apply": [],
                "conflicts": [],
                "failed": 0,
            }
            continue
        try:
            raw_res = dict(
                do_remote(
                    m.name,
                    dry_run=dry_run,
                    pull=pull,
                    packages=packages,
                    include_all=include_all,
                    hc_binary=hc_binary,
                    remote_factory_bin=remote_factory_bin,
                    timeout_s=timeout_s,
                )
            )
            if isinstance(raw_res.get("hosts"), Mapping):
                extracted = _extract_host_sync_counts(raw_res, m.name)
                if "applied" not in extracted and isinstance(raw_res.get("applied"), list):
                    extracted["applied"] = raw_res["applied"]
                host_res = extracted
            else:
                host_res = raw_res
            host_res.setdefault("ok", int(host_res.get("failed", 0) or 0) == 0 and not host_res.get("error"))
        except Exception as exc:
            host_res = {
                "ok": False,
                "error": str(exc),
                "applied": [],
                "would_apply": [],
                "conflicts": [],
                "failed": 1,
            }
        hosts_out[m.name] = host_res

    applied_count = 0
    would_apply_count = 0
    failed_hosts = 0
    for h_name, h_res in hosts_out.items():
        if h_name in offline_machines:
            continue
        applied_count += len(h_res.get("applied") or ())
        would_apply_count += len(h_res.get("would_apply") or ())
        if not h_res.get("ok", True) or int(h_res.get("failed", 0) or 0) > 0:
            failed_hosts += 1

    return {
        "dry_run": dry_run,
        "local_only": local_only,
        "host": local_host,
        "role": cfg.role,
        "hosts": hosts_out,
        "offline_machines": offline_machines,
        "summary": {
            "ok": failed_hosts == 0,
            "hosts_total": len(hosts_out) - len(offline_machines),
            "failed_hosts": failed_hosts,
            "applied_packages": applied_count,
            "would_apply_packages": would_apply_count,
            "offline_machines": len(offline_machines),
        },
    }


def format_fleet_sync_dotfiles_text(report: Mapping[str, Any]) -> str:
    """Render a concise summary of local and remote dotfiles pull + stow/install results."""
    summary = report.get("summary") or {}
    mode = "DRY-RUN" if report.get("dry_run") else "APPLY"
    lines = [
        f"Fleet Dotfiles {mode} ({report.get('host', 'local')} / {report.get('role', 'standalone')}): "
        f"ok={summary.get('ok', False)} applied={summary.get('applied_packages', 0)} "
        f"would_apply={summary.get('would_apply_packages', 0)} failed_hosts={summary.get('failed_hosts', 0)}"
    ]
    offline = set(str(m) for m in (report.get("offline_machines") or ()))
    if offline:
        lines.append(f"Offline machines: {', '.join(sorted(offline))}")
    for h_name, h_res in sorted((report.get("hosts") or {}).items()):
        if h_name in offline:
            lines.append(f"  {h_name}: offline ({h_res.get('error', 'unreachable')})")
            continue
        pkgs = h_res.get("would_apply") if report.get("dry_run") else h_res.get("applied")
        pkg_text = ",".join(str(p) for p in (pkgs or ())) or "-"
        sha = h_res.get("head_sha") or "-"
        err = f" error={h_res['error']}" if h_res.get("error") else ""
        svcs = h_res.get("services") or {}
        svc_part = f" services=[{','.join(f'{k}={v}' for k, v in sorted(svcs.items()))}]" if svcs else ""
        warns = h_res.get("warnings") or ()
        warn_part = f" warnings=[{'; '.join(str(w) for w in warns)}]" if warns else ""
        lines.append(
            f"  {h_name}: ok={h_res.get('ok', True)} head={sha} pulled={h_res.get('pulled', False)} "
            f"packages=[{pkg_text}] failed={h_res.get('failed', 0)}{svc_part}{warn_part}{err}"
        )
    return "\n".join(lines)


DEFAULT_FORGEJO_SSH_BASE = "ssh://git@git.butakov.su:2222"
DEFAULT_FORGEJO_OWNER = "nevalions"
_CLONE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CLONE_SECRET_ENV_KEYS: tuple[str, ...] = ("FORGEJO_TOKEN", "GITEA_TOKEN", "HONCHO_API_KEY")
_CLONE_FORBIDDEN_QUERY_KEYS: frozenset[str] = frozenset(
    {"token", "access_token", "private_token", "password"}
)


def _validate_clone_slug(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.startswith("-")
        or "/" in cleaned
        or "\\" in cleaned
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        or not _CLONE_SLUG_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def _validate_clone_remote_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw or raw.startswith("-") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"Invalid remote URL: {url!r}")
    if "://" not in raw:
        no_query = raw.split("?", 1)[0]
        if "?" in raw:
            for key, _val in parse_qsl(raw.split("?", 1)[1], keep_blank_values=True):
                if key.strip().lower() in _CLONE_FORBIDDEN_QUERY_KEYS:
                    raise ValueError("Remote URL must not include token or password query parameters")
        head = no_query.split("/", 1)[0]
        if "@" in head:
            userinfo, _rest = head.split("@", 1)
            if ":" in userinfo:
                raise ValueError("Remote URL must not embed credentials or tokens")
        return raw
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if parsed.query:
        for key, _val in parse_qsl(parsed.query, keep_blank_values=True):
            if key.strip().lower() in _CLONE_FORBIDDEN_QUERY_KEYS:
                raise ValueError("Remote URL must not include token or password query parameters")
    if scheme in ("http", "https", "file"):
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ValueError("Remote URL must not embed credentials or tokens")
        if scheme in ("http", "https") and not parsed.hostname:
            raise ValueError(f"Invalid remote URL (missing host): {url!r}")
        return raw
    if scheme == "ssh":
        if parsed.password is not None:
            raise ValueError("SSH remote URL must not embed a password")
        if not parsed.hostname:
            raise ValueError(f"Invalid SSH remote URL (missing host): {url!r}")
        return raw
    if parsed.password is not None or (parsed.username is not None and scheme not in ("ssh", "git+ssh")):
        raise ValueError("Remote URL must not embed credentials or tokens")
    return raw


def _collect_clone_secrets(extra_secrets: Sequence[str] = ()) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for key in _CLONE_SECRET_ENV_KEYS:
        val = os.environ.get(key, "")
        if val and val not in seen:
            seen.add(val)
            found.append(val)
    for raw in extra_secrets:
        s = str(raw or "")
        if s and s not in seen:
            seen.add(s)
            found.append(s)
    return found


def _sanitized_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for key in _CLONE_SECRET_ENV_KEYS:
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _beads_has_healthy_dolt(dest: Path) -> bool:
    layout = inspect_embeddeddolt_layout(dest)
    if layout.get("active_database_healthy"):
        return True
    if layout.get("incomplete_active"):
        return False
    if any(bool(db.get("healthy")) for db in (layout.get("databases") or ()) if isinstance(db, Mapping)):
        return True
    return (dest / ".beads" / "dolt").is_dir()


def _needs_beads_dir_chmod(beads_dir: Path, *, mode: int = 0o700) -> bool:
    try:
        if beads_dir.is_symlink() or not beads_dir.is_dir():
            return False
        st = beads_dir.lstat()
        return st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) != mode
    except OSError:
        return False


def _scrub_clone_actions(actions: Sequence[str], secrets: Sequence[str]) -> list[str]:
    return [scrub_repo_init_secrets(item, secrets) for item in actions]


def _extract_host_clone_result(payload: Mapping[str, Any], machine: str) -> dict[str, Any]:
    hosts = payload.get("hosts")
    if isinstance(hosts, Mapping):
        if machine in hosts and isinstance(hosts[machine], Mapping):
            return dict(hosts[machine])
        for h_res in hosts.values():
            if isinstance(h_res, Mapping):
                return dict(h_res)
    return dict(payload)


def clone_local_repo(
    name: str,
    *,
    owner: str = DEFAULT_FORGEJO_OWNER,
    repo_dir: str | Path | None = None,
    remote_url: str | None = None,
    dry_run: bool = False,
    timeout_s: float = 120.0,
    secrets: Sequence[str] = (),
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Clone a repository locally if missing and idempotently apply per-clone Dolt/git bootstrap."""
    clean_name = _validate_clone_slug(name, "repository name")
    clean_owner = _validate_clone_slug(owner, "owner")
    effective_remote_url = (
        _validate_clone_remote_url(remote_url)
        if remote_url is not None
        else f"{DEFAULT_FORGEJO_SSH_BASE}/{clean_owner}/{clean_name}.git"
    )
    active_secrets = _collect_clone_secrets(secrets)
    git_env = _sanitized_git_env()
    runner = run_fn or subprocess.run

    raw_dest = Path(repo_dir).expanduser() if repo_dir else (Path.home() / "code" / clean_name)
    is_target_symlink = raw_dest.is_symlink()
    dest = raw_dest if is_target_symlink else raw_dest.resolve()

    base_out: dict[str, Any] = {
        "name": clean_name,
        "owner": clean_owner,
        "repo_dir": str(dest),
        "remote_url": scrub_repo_init_secrets(effective_remote_url, active_secrets),
        "dry_run": dry_run,
    }

    def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "env": git_env,
            "stdin": subprocess.DEVNULL,
            "timeout": timeout_s,
            "check": False,
        }
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        return runner(cmd, **kwargs)

    def _cmd_err(proc: subprocess.CompletedProcess[str], fallback: str) -> str:
        raw = (proc.stderr or proc.stdout or fallback).strip()
        return scrub_repo_init_secrets(raw[:500], active_secrets)

    if is_target_symlink or (dest.exists() and not (dest / ".git").exists()):
        is_empty_dir = not is_target_symlink and dest.is_dir() and not any(dest.iterdir())
        if not is_empty_dir:
            return {
                **base_out,
                "ok": False,
                "status": "conflict_non_git",
                "cloned": False,
                "already_present": True,
                "dirty": False,
                "bootstrapped": False,
                "actions": [],
                "error": scrub_repo_init_secrets(
                    f"Target path exists and is not a git repository: {dest}",
                    active_secrets,
                ),
                "failed": 1,
            }

    if not is_target_symlink and (dest / ".git").exists():
        st_proc = _run_cmd(["git", "status", "--porcelain"], cwd=dest)
        dirty = bool((st_proc.stdout or "").strip()) if st_proc.returncode == 0 else False
        actions: list[str] = []
        bootstrapped = False

        beads_dir = dest / ".beads"
        if beads_dir.is_dir():
            if not _beads_has_healthy_dolt(dest):
                if dry_run:
                    actions.append("bd bootstrap --yes")
                else:
                    boot_proc = _run_cmd(["bd", "bootstrap", "--yes"], cwd=dest)
                    if boot_proc.returncode != 0:
                        return {
                            **base_out,
                            "ok": False,
                            "status": "bootstrap_failed",
                            "cloned": False,
                            "already_present": True,
                            "dirty": dirty,
                            "bootstrapped": False,
                            "actions": _scrub_clone_actions(actions, active_secrets),
                            "error": _cmd_err(boot_proc, f"bd bootstrap exited {boot_proc.returncode}"),
                            "failed": 1,
                        }
                    bootstrapped = True
                    actions.append("bd bootstrap --yes")
            if _needs_beads_dir_chmod(beads_dir):
                if dry_run:
                    actions.append("chmod 700 .beads")
                elif _ensure_beads_dir_mode(beads_dir):
                    actions.append("chmod 700 .beads")

        for key, expected in (("beads.role", "maintainer"), ("core.hooksPath", ".githooks")):
            get_proc = _run_cmd(["git", "config", "--local", "--get", key], cwd=dest)
            current = (get_proc.stdout or "").strip() if get_proc.returncode == 0 else ""
            if current != expected:
                if dry_run:
                    actions.append(f"git config --local {key} {expected}")
                else:
                    set_proc = _run_cmd(["git", "config", "--local", key, expected], cwd=dest)
                    if set_proc.returncode != 0:
                        return {
                            **base_out,
                            "ok": False,
                            "status": "config_failed",
                            "cloned": False,
                            "already_present": True,
                            "dirty": dirty,
                            "bootstrapped": bootstrapped,
                            "actions": _scrub_clone_actions(actions, active_secrets),
                            "error": _cmd_err(set_proc, f"git config {key} exited {set_proc.returncode}"),
                            "failed": 1,
                        }
                    actions.append(f"git config --local {key} {expected}")

        return {
            **base_out,
            "ok": True,
            "status": "already_present",
            "cloned": False,
            "already_present": True,
            "dirty": dirty,
            "bootstrapped": bootstrapped,
            "actions": _scrub_clone_actions(actions, active_secrets),
            "failed": 0,
        }

    if dry_run:
        planned = [
            f"git clone -- {effective_remote_url} {dest}",
            "bd bootstrap --yes",
            "chmod 700 .beads",
            "git config --local beads.role maintainer",
            "git config --local core.hooksPath .githooks",
        ]
        return {
            **base_out,
            "ok": True,
            "status": "would_clone",
            "cloned": False,
            "already_present": False,
            "dirty": False,
            "bootstrapped": False,
            "actions": _scrub_clone_actions(planned, active_secrets),
            "failed": 0,
        }

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            **base_out,
            "ok": False,
            "status": "clone_failed",
            "cloned": False,
            "already_present": False,
            "dirty": False,
            "bootstrapped": False,
            "actions": [],
            "error": scrub_repo_init_secrets(str(exc), active_secrets),
            "failed": 1,
        }

    clone_proc = _run_cmd(["git", "clone", "--", effective_remote_url, str(dest)])
    if clone_proc.returncode != 0:
        return {
            **base_out,
            "ok": False,
            "status": "clone_failed",
            "cloned": False,
            "already_present": False,
            "dirty": False,
            "bootstrapped": False,
            "actions": [],
            "error": _cmd_err(clone_proc, f"git clone exited {clone_proc.returncode}"),
            "failed": 1,
        }

    actions = [f"git clone -- {effective_remote_url} {dest}"]
    bootstrapped = False
    beads_dir = dest / ".beads"
    if beads_dir.is_dir():
        chmod_logged = False
        if _ensure_beads_dir_mode(beads_dir):
            actions.append("chmod 700 .beads")
            chmod_logged = True
        boot_proc = _run_cmd(["bd", "bootstrap", "--yes"], cwd=dest)
        if boot_proc.returncode != 0:
            return {
                **base_out,
                "ok": False,
                "status": "bootstrap_failed",
                "cloned": True,
                "already_present": False,
                "dirty": False,
                "bootstrapped": False,
                "actions": _scrub_clone_actions(actions, active_secrets),
                "error": _cmd_err(boot_proc, f"bd bootstrap exited {boot_proc.returncode}"),
                "failed": 1,
            }
        bootstrapped = True
        actions.append("bd bootstrap --yes")
        if _ensure_beads_dir_mode(beads_dir) and not chmod_logged:
            actions.append("chmod 700 .beads")

    for key, value in (("beads.role", "maintainer"), ("core.hooksPath", ".githooks")):
        set_proc = _run_cmd(["git", "config", "--local", key, value], cwd=dest)
        if set_proc.returncode != 0:
            return {
                **base_out,
                "ok": False,
                "status": "config_failed",
                "cloned": True,
                "already_present": False,
                "dirty": False,
                "bootstrapped": bootstrapped,
                "actions": _scrub_clone_actions(actions, active_secrets),
                "error": _cmd_err(set_proc, f"git config {key} exited {set_proc.returncode}"),
                "failed": 1,
            }
        actions.append(f"git config --local {key} {value}")

    return {
        **base_out,
        "ok": True,
        "status": "cloned",
        "cloned": True,
        "already_present": False,
        "dirty": False,
        "bootstrapped": bootstrapped,
        "actions": _scrub_clone_actions(actions, active_secrets),
        "failed": 0,
    }


def _run_remote_clone_repo(
    machine: str,
    *,
    name: str,
    owner: str = DEFAULT_FORGEJO_OWNER,
    repo_dir: str | Path | None = None,
    remote_url: str | None = None,
    dry_run: bool = False,
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    timeout_s: float = 120.0,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    active_secrets = _collect_clone_secrets(secrets)
    argv = ["fleet", "clone-repo", name, "--owner", owner, "--local", "--json"]
    if repo_dir is not None:
        argv.extend(["--repo-dir", str(repo_dir)])
    if remote_url is not None:
        argv.extend(["--remote-url", remote_url])
    if dry_run:
        argv.append("--dry-run")

    proc = run_remote_factory_ctl(
        machine,
        argv,
        hc_binary=hc_binary,
        remote_factory_bin=remote_factory_bin,
        timeout_s=timeout_s,
        capture_output=True,
    )
    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
            if isinstance(payload, Mapping):
                extracted = _extract_host_clone_result(payload, machine)
                if isinstance(extracted.get("error"), str):
                    extracted["error"] = scrub_repo_init_secrets(extracted["error"], active_secrets)
                if isinstance(extracted.get("actions"), list):
                    extracted["actions"] = _scrub_clone_actions(
                        [str(a) for a in extracted["actions"]], active_secrets
                    )
                if isinstance(extracted.get("remote_url"), str):
                    extracted["remote_url"] = scrub_repo_init_secrets(
                        extracted["remote_url"], active_secrets
                    )
                return extracted
        except ValueError:
            pass

    err_text = (proc.stderr or proc.stdout or f"remote clone-repo exited {proc.returncode}").strip()
    return {
        "ok": False,
        "status": "remote_failed",
        "cloned": False,
        "already_present": False,
        "dirty": False,
        "bootstrapped": False,
        "actions": [],
        "error": scrub_repo_init_secrets(err_text[:500], active_secrets),
        "failed": 1,
    }


def clone_fleet_repo(
    cfg: FleetConfig,
    *,
    name: str,
    owner: str = DEFAULT_FORGEJO_OWNER,
    repo_dir: str | Path | None = None,
    remote_url: str | None = None,
    dry_run: bool = False,
    local_only: bool = False,
    include_local: bool = True,
    machine_filter: Sequence[str] = (),
    hc_binary: str = "hc",
    remote_factory_bin: str = "factory-ctl",
    machines_override: Sequence[FleetMachine | str] | None = None,
    local_clone_fn: Callable[..., Mapping[str, Any]] | None = None,
    remote_clone_fn: Callable[..., Mapping[str, Any]] | None = None,
    timeout_s: float = 120.0,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Clone and bootstrap a repository locally and/or across connected `hc` fleet workers."""
    clean_name = _validate_clone_slug(name, "repository name")
    clean_owner = _validate_clone_slug(owner, "owner")
    validated_remote = _validate_clone_remote_url(remote_url) if remote_url is not None else None
    effective_remote_url = (
        validated_remote
        if validated_remote is not None
        else f"{DEFAULT_FORGEJO_SSH_BASE}/{clean_owner}/{clean_name}.git"
    )
    active_secrets = _collect_clone_secrets(secrets)
    local_host = cfg.resolved_host_name()
    do_local = local_clone_fn or clone_local_repo
    do_remote = remote_clone_fn or _run_remote_clone_repo

    hosts_out: dict[str, dict[str, Any]] = {}
    offline_machines: list[str] = []

    if include_local:
        local_res = dict(
            do_local(
                clean_name,
                owner=clean_owner,
                repo_dir=repo_dir,
                remote_url=validated_remote,
                dry_run=dry_run,
                timeout_s=timeout_s,
                secrets=active_secrets,
            )
        )
        local_res.setdefault("ok", int(local_res.get("failed", 0) or 0) == 0)
        if isinstance(local_res.get("error"), str):
            local_res["error"] = scrub_repo_init_secrets(local_res["error"], active_secrets)
        hosts_out[local_host] = local_res

    target_machines: list[FleetMachine] = []
    if not local_only and not (cfg.role == "standalone" and machines_override is None):
        if machines_override is not None:
            target_machines = [
                m if isinstance(m, FleetMachine) else FleetMachine(name=str(m), state="connected")
                for m in machines_override
            ]
        else:
            target_machines = discover_hc_machines(cfg=cfg, hc_binary=hc_binary)
        m_filters = {m.strip() for m in machine_filter if m and m.strip()}
        if m_filters:
            target_machines = [m for m in target_machines if m.name in m_filters]

    for m in target_machines:
        if not m.connected:
            offline_machines.append(m.name)
            hosts_out[m.name] = {
                "ok": False,
                "state": m.state,
                "status": "offline",
                "error": scrub_repo_init_secrets(m.why or m.state, active_secrets),
                "cloned": False,
                "already_present": False,
                "dirty": False,
                "bootstrapped": False,
                "actions": [],
                "failed": 0,
            }
            continue
        try:
            raw_res = dict(
                do_remote(
                    m.name,
                    name=clean_name,
                    owner=clean_owner,
                    repo_dir=repo_dir,
                    remote_url=validated_remote,
                    dry_run=dry_run,
                    hc_binary=hc_binary,
                    remote_factory_bin=remote_factory_bin,
                    timeout_s=timeout_s,
                    secrets=active_secrets,
                )
            )
            host_res = _extract_host_clone_result(raw_res, m.name)
            host_res.setdefault(
                "ok",
                int(host_res.get("failed", 0) or 0) == 0 and not host_res.get("error"),
            )
            if isinstance(host_res.get("error"), str):
                host_res["error"] = scrub_repo_init_secrets(host_res["error"], active_secrets)
        except Exception as exc:
            host_res = {
                "ok": False,
                "status": "remote_failed",
                "error": scrub_repo_init_secrets(str(exc), active_secrets),
                "cloned": False,
                "already_present": False,
                "dirty": False,
                "bootstrapped": False,
                "actions": [],
                "failed": 1,
            }
        hosts_out[m.name] = host_res

    failed_hosts = 0
    cloned_count = 0
    already_present_count = 0
    would_clone_count = 0
    for h_name, h_res in hosts_out.items():
        if h_name in offline_machines:
            continue
        if h_res.get("cloned"):
            cloned_count += 1
        if h_res.get("already_present") and h_res.get("ok", True):
            already_present_count += 1
        if h_res.get("status") == "would_clone":
            would_clone_count += 1
        if not h_res.get("ok", True) or int(h_res.get("failed", 0) or 0) > 0:
            failed_hosts += 1

    return {
        "dry_run": dry_run,
        "local_only": local_only,
        "include_local": include_local,
        "host": local_host,
        "role": cfg.role,
        "name": clean_name,
        "owner": clean_owner,
        "remote_url": scrub_repo_init_secrets(effective_remote_url, active_secrets),
        "hosts": hosts_out,
        "offline_machines": offline_machines,
        "summary": {
            "ok": failed_hosts == 0,
            "hosts_total": len(hosts_out) - len(offline_machines),
            "failed_hosts": failed_hosts,
            "cloned": cloned_count,
            "already_present": already_present_count,
            "would_clone": would_clone_count,
            "offline_machines": len(offline_machines),
        },
    }


def format_fleet_clone_repo_text(report: Mapping[str, Any]) -> str:
    """Render a concise summary of local and remote repo clone/bootstrap results."""
    summary = report.get("summary") or {}
    mode = "DRY-RUN" if report.get("dry_run") else "APPLY"
    slug = f"{report.get('owner', DEFAULT_FORGEJO_OWNER)}/{report.get('name', '')}"
    lines = [
        f"Fleet Clone-Repo {mode} {slug} ({report.get('host', 'local')} / {report.get('role', 'standalone')}): "
        f"ok={summary.get('ok', False)} cloned={summary.get('cloned', 0)} "
        f"already_present={summary.get('already_present', 0)} "
        f"would_clone={summary.get('would_clone', 0)} "
        f"offline={summary.get('offline_machines', 0)} "
        f"failed_hosts={summary.get('failed_hosts', 0)}"
    ]
    offline = set(str(m) for m in (report.get("offline_machines") or ()))
    if offline:
        lines.append(f"Offline machines: {', '.join(sorted(offline))}")
    for h_name, h_res in sorted((report.get("hosts") or {}).items()):
        if h_name in offline:
            lines.append(f"  {h_name}: offline ({h_res.get('error', 'unreachable')})")
            continue
        status = str(h_res.get("status") or ("ok" if h_res.get("ok", True) else "failed"))
        dirty_part = " dirty=True" if h_res.get("dirty") else ""
        boot_part = " bootstrapped=True" if h_res.get("bootstrapped") else ""
        err = f" error={h_res['error']}" if h_res.get("error") else ""
        lines.append(
            f"  {h_name}: ok={h_res.get('ok', True)} status={status}{dirty_part}{boot_part} "
            f"failed={h_res.get('failed', 0)}{err}"
        )
    return "\n".join(lines)
