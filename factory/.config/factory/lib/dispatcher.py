"""Durable SQLite-backed autonomous dispatcher and multi-stage pipeline advancer."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from .beads import collect_local_beads, discover_local_bead_repos, list_labeled_ready_beads
from .fleet import split_machine_key
from .git_freshness import _detect_default_branch, resolve_origin_base
from .ledger import (
    DispatchItemRecord,
    DispatchPipelineRecord,
    FactoryLedger,
)
from .proactive import (
    ProactiveCandidate,
    ProactiveConfig,
    canonical_repo_name,
    dedupe_proactive_candidates,
    extract_open_blocking_dependencies,
    is_epic_issue,
    load_proactive_config,
    merge_proactive_closed_issues,
)

DISPATCH_PIPELINE_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "paused_human_decision",
    "paused_manual_deploy",
    "completed",
    "dead_letter",
    "cancelled",
)

DISPATCH_ITEM_STATUSES: tuple[str, ...] = (
    "waiting_deps",
    "pending",
    "leased",
    "running",
    "retry_backoff",
    "paused_human_decision",
    "paused_manual_deploy",
    "completed",
    "dead_letter",
    "cancelled",
)

ACTIVE_DISPATCH_STATUSES: frozenset[str] = frozenset(
    {"waiting_deps", "pending", "leased", "running", "retry_backoff"}
)
PAUSED_DISPATCH_STATUSES: frozenset[str] = frozenset(
    {"paused_human_decision", "paused_manual_deploy"}
)
TERMINAL_DISPATCH_STATUSES: frozenset[str] = frozenset(
    {"completed", "dead_letter", "cancelled"}
)
_NON_SPAWNABLE_LANE_STATUSES: frozenset[str] = frozenset({"CANCELLED"})
_TERMINAL_RELEASE_SETTLED: frozenset[str] = frozenset({"deployed", "skipped", "superseded"})
_TERMINAL_RELEASE_FAILED: frozenset[str] = frozenset(
    {"failed", "deploy_failed", "ci_failed", "rollout_failed"}
)
_TERMINAL_BEAD_STATUSES: frozenset[str] = frozenset({"closed", "cancelled", "canceled", "done"})
_DEFAULT_DISPATCH_LABELS: tuple[str, ...] = ("auto-factory", "pipeline", "niche-pipeline")
_DEFAULT_HUMAN_GATE_LABELS: tuple[str, ...] = (
    "human-decision",
    "human-gate",
    "needs-human",
    "await-human",
)
_KV_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(pipeline_id|stage|stage_order|depends_on|human_decision_gate|deploy_mode)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)


def default_dispatcher_config_path() -> Path:
    override = os.environ.get("FACTORY_DISPATCHER_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "factory" / "dispatcher.json"


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    return default


def _parse_str_tuple(raw: Any, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if raw is None:
        return default
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return tuple(dict.fromkeys(parts))
    if isinstance(raw, (list, tuple, set)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
        return tuple(dict.fromkeys(parts))
    return default


@dataclass(frozen=True)
class DispatcherConfig:
    enabled: bool = False
    paused: bool = False
    poll_interval_s: float = 30.0
    max_concurrent_lanes: int = 3
    lease_seconds: float = 180.0
    max_attempts: int = 3
    base_backoff_s: float = 60.0
    max_backoff_s: float = 1800.0
    circuit_breaker_threshold: int = 2
    circuit_breaker_cooldown_s: float = 300.0
    require_origin_fresh: bool = True
    auto_advance_lanes: bool = True
    dispatch_labels: tuple[str, ...] = _DEFAULT_DISPATCH_LABELS
    human_gate_labels: tuple[str, ...] = _DEFAULT_HUMAN_GATE_LABELS
    allow_repos: tuple[str, ...] = ()
    disabled_repos: tuple[str, ...] = ()
    inherit_proactive_disabled_repos: bool = True
    sync_thinker_progress: bool = True
    owner_id: str = ""
    default_max_lanes_per_host: int = 4
    default_max_held_lanes: int = 4

    def validate(self) -> list[str]:
        errs: list[str] = []
        if self.poll_interval_s < 0:
            errs.append("poll_interval_s must be >= 0")
        if self.max_concurrent_lanes < 0:
            errs.append("max_concurrent_lanes must be >= 0")
        if self.lease_seconds < 1:
            errs.append("lease_seconds must be >= 1")
        if self.max_attempts < 1:
            errs.append("max_attempts must be >= 1")
        if self.base_backoff_s < 0:
            errs.append("base_backoff_s must be >= 0")
        if self.max_backoff_s < self.base_backoff_s:
            errs.append("max_backoff_s must be >= base_backoff_s")
        if self.circuit_breaker_threshold < 1:
            errs.append("circuit_breaker_threshold must be >= 1")
        if self.circuit_breaker_cooldown_s < 0:
            errs.append("circuit_breaker_cooldown_s must be >= 0")
        return errs

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "paused": self.paused,
            "poll_interval_s": self.poll_interval_s,
            "max_concurrent_lanes": self.max_concurrent_lanes,
            "lease_seconds": self.lease_seconds,
            "max_attempts": self.max_attempts,
            "base_backoff_s": self.base_backoff_s,
            "max_backoff_s": self.max_backoff_s,
            "circuit_breaker_threshold": self.circuit_breaker_threshold,
            "circuit_breaker_cooldown_s": self.circuit_breaker_cooldown_s,
            "require_origin_fresh": self.require_origin_fresh,
            "auto_advance_lanes": self.auto_advance_lanes,
            "dispatch_labels": list(self.dispatch_labels),
            "human_gate_labels": list(self.human_gate_labels),
            "allow_repos": list(self.allow_repos),
            "disabled_repos": list(self.disabled_repos),
            "inherit_proactive_disabled_repos": self.inherit_proactive_disabled_repos,
            "sync_thinker_progress": self.sync_thinker_progress,
            "owner_id": self.owner_id,
            "default_max_lanes_per_host": self.default_max_lanes_per_host,
            "default_max_held_lanes": self.default_max_held_lanes,
        }


def load_dispatcher_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> DispatcherConfig:
    environ = os.environ if env is None else env
    path = config_path or default_dispatcher_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    enabled = _parse_bool(data.get("enabled"), False)
    if "FACTORY_DISPATCHER_ENABLED" in environ:
        enabled = _parse_bool(environ.get("FACTORY_DISPATCHER_ENABLED"), enabled)
    paused = _parse_bool(data.get("paused"), False)
    if "FACTORY_DISPATCHER_PAUSED" in environ:
        paused = _parse_bool(environ.get("FACTORY_DISPATCHER_PAUSED"), paused)

    return DispatcherConfig(
        enabled=enabled,
        paused=paused,
        poll_interval_s=max(0.0, float(data.get("poll_interval_s", 30.0))),
        max_concurrent_lanes=max(0, int(data.get("max_concurrent_lanes", 3))),
        lease_seconds=max(1.0, float(data.get("lease_seconds", 180.0))),
        max_attempts=max(1, int(data.get("max_attempts", 3))),
        base_backoff_s=max(0.0, float(data.get("base_backoff_s", 60.0))),
        max_backoff_s=max(0.0, float(data.get("max_backoff_s", 1800.0))),
        circuit_breaker_threshold=max(1, int(data.get("circuit_breaker_threshold", 2))),
        circuit_breaker_cooldown_s=max(0.0, float(data.get("circuit_breaker_cooldown_s", 300.0))),
        require_origin_fresh=_parse_bool(data.get("require_origin_fresh"), True),
        auto_advance_lanes=_parse_bool(data.get("auto_advance_lanes"), True),
        dispatch_labels=_parse_str_tuple(data.get("dispatch_labels"), _DEFAULT_DISPATCH_LABELS),
        human_gate_labels=_parse_str_tuple(data.get("human_gate_labels"), _DEFAULT_HUMAN_GATE_LABELS),
        allow_repos=_parse_str_tuple(data.get("allow_repos"), ()),
        disabled_repos=_parse_str_tuple(data.get("disabled_repos"), ()),
        inherit_proactive_disabled_repos=_parse_bool(data.get("inherit_proactive_disabled_repos"), True),
        sync_thinker_progress=_parse_bool(data.get("sync_thinker_progress"), True),
        owner_id=str(data.get("owner_id") or "").strip(),
        default_max_lanes_per_host=max(1, int(data.get("default_max_lanes_per_host", 4))),
        default_max_held_lanes=max(0, int(data.get("default_max_held_lanes", 4))),
    )


def save_dispatcher_config(
    cfg: DispatcherConfig,
    config_path: Path | None = None,
) -> Path:
    errs = cfg.validate()
    if errs:
        raise ValueError(f"Invalid DispatcherConfig: {'; '.join(errs)}")
    path = config_path or default_dispatcher_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".dispatcher-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def update_dispatcher_config(
    updates: Mapping[str, Any],
    *,
    config_path: Path | None = None,
) -> DispatcherConfig:
    cur = load_dispatcher_config(config_path)
    merged = replace(cur, **dict(updates))
    save_dispatcher_config(merged, config_path)
    return merged


def canonical_dispatch_item_key(
    repo: str,
    issue_id: str,
    *,
    repo_path: str = "",
    machine: str = "",
) -> str:
    norm_repo = canonical_repo_name(repo, repo_path, machine)
    return f"{norm_repo}:{str(issue_id).strip()}"


def _get_field(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def extract_pipeline_metadata(bead: Any) -> dict[str, Any]:
    raw_labels = _get_field(bead, "labels", ()) or ()
    labels = [str(lb).strip() for lb in raw_labels if str(lb).strip()]
    labels_lower = [lb.lower() for lb in labels]
    pipeline_id = ""
    stage_name = ""
    stage_order = 0
    depends_on: list[str] = []
    human_decision_gate = False
    deploy_mode = ""

    for lb in labels:
        low = lb.lower()
        if low.startswith("pipeline:") and len(lb) > 9:
            pipeline_id = lb.split(":", 1)[1].strip()
        elif low.startswith("stage:") and len(lb) > 6:
            val = lb.split(":", 1)[1].strip()
            stage_name = val
            if val.isdigit():
                stage_order = int(val)
        elif low.startswith(("deploy-mode:", "deploy_mode:")):
            dm = lb.split(":", 1)[1].strip().lower()
            if dm in ("auto", "manual"):
                deploy_mode = dm
        elif low in _DEFAULT_HUMAN_GATE_LABELS:
            human_decision_gate = True

    text_blocks = [
        str(_get_field(bead, "description", "") or _get_field(bead, "body", "") or ""),
        str(_get_field(bead, "notes", "") or ""),
    ]
    for block in text_blocks:
        for line in block.splitlines():
            m = _KV_LINE_RE.match(line)
            if not m:
                continue
            key = m.group(1).strip().lower()
            val = m.group(2).strip()
            if key == "pipeline_id" and val:
                pipeline_id = val
            elif key == "stage" and val:
                stage_name = val
                if val.isdigit() and not stage_order:
                    stage_order = int(val)
            elif key == "stage_order":
                try:
                    stage_order = int(val)
                except ValueError:
                    pass
            elif key == "depends_on" and val:
                for tok in re.split(r"[\s,;]+", val):
                    cleaned = tok.strip()
                    if cleaned and cleaned not in depends_on:
                        depends_on.append(cleaned)
            elif key == "human_decision_gate":
                human_decision_gate = _parse_bool(val, human_decision_gate)
            elif key == "deploy_mode":
                dm = val.lower()
                if dm in ("auto", "manual"):
                    deploy_mode = dm

    return {
        "pipeline_id": pipeline_id,
        "stage_name": stage_name,
        "stage_order": stage_order,
        "depends_on": tuple(dict.fromkeys(depends_on)),
        "human_decision_gate": human_decision_gate,
        "deploy_mode": deploy_mode,
        "labels": tuple(labels),
        "labels_lower": tuple(labels_lower),
    }


def is_pipeline_eligible_bead(
    bead: Any,
    cfg: DispatcherConfig,
    *,
    registered_pipeline_ids: set[str] | frozenset[str] = frozenset(),
) -> bool:
    status_l = str(_get_field(bead, "status", "") or "").strip().lower()
    if status_l not in ("open", "ready", "in_progress", "blocked"):
        return False
    issue_type = str(_get_field(bead, "issue_type", "") or "").strip()
    title = str(_get_field(bead, "title", "") or "").strip()
    meta = extract_pipeline_metadata(bead)
    if is_epic_issue(issue_type=issue_type, title=title, labels=meta["labels"]):
        return False
    dispatch_set = {lb.strip().lower() for lb in cfg.dispatch_labels if lb.strip()}
    if any(lb in dispatch_set for lb in meta["labels_lower"]):
        return True
    if meta["pipeline_id"]:
        return True
    return False


def _read_worktree_artifact_json(worktree_path: str | None, name: str) -> dict[str, Any] | None:
    if not worktree_path:
        return None
    p = Path(worktree_path) / ".factory" / name
    if not p.is_file():
        return None
    try:
        parsed = json.loads(p.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _lane_artifact_ready_to_advance(lane: Any) -> str | None:
    status = str(getattr(lane, "status", "") or "").strip().upper()
    if status != "RUN":
        return None
    if str(getattr(lane, "machine", "") or "").strip():
        return None
    wt_raw = getattr(lane, "worktree_path", None)
    if not wt_raw:
        return None
    wt = Path(str(wt_raw))
    if not wt.is_dir():
        return None
    stage = str(getattr(lane, "stage", "") or "").strip().lower()
    fdir = wt / ".factory"
    if stage == "plan":
        p = fdir / "plan.md"
        if p.is_file() and p.stat().st_size > 0:
            return "plan.md"
    elif stage == "implement":
        cand = _read_worktree_artifact_json(str(wt), "candidate.json")
        if cand is not None:
            return "candidate.json"
    elif stage == "review":
        review_path = fdir / "review.md"
        if review_path.is_file():
            try:
                text = review_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            if "VERDICT:" not in text:
                return None
            cand = _read_worktree_artifact_json(str(wt), "candidate.json")
            sha = str((cand or {}).get("candidate_sha256") or "").strip()
            if sha and sha not in text:
                return None
            return "review.md"
    elif stage == "deliver":
        delivery = _read_worktree_artifact_json(str(wt), "delivery.json")
        if delivery and str(delivery.get("status") or "").strip().lower() in (
            "delivered",
            "pr_ci_passed",
        ):
            return "delivery.json"
    elif stage == "closeout":
        closeout = _read_worktree_artifact_json(str(wt), "closeout.json")
        if closeout is not None:
            return "closeout.json"
    return None


def _release_deploy_mode(release: Any) -> str:
    if release is None:
        return ""
    direct = str(getattr(release, "deploy_mode", "") or "").strip().lower()
    if direct:
        return direct
    meta = getattr(release, "meta", None)
    if isinstance(meta, Mapping):
        return str(meta.get("deploy_mode") or "").strip().lower()
    return ""


def _human_gate_cleared(item: DispatchItemRecord) -> bool:
    if item.meta.get("human_decision_approved"):
        return True
    dec_at = item.meta.get("human_decision_at")
    if isinstance(dec_at, (int, float)) and not isinstance(dec_at, bool):
        if item.paused_at is None or float(dec_at) >= float(item.paused_at):
            return True
    return False


def _detect_human_decision_gate(
    item: DispatchItemRecord,
    lane: Any | None,
    *,
    human_gate_labels: Sequence[str],
) -> str:
    gate_set = {lb.strip().lower() for lb in human_gate_labels if lb.strip()}
    item_has_gate = bool(item.human_decision_gate) or any(
        lb.strip().lower() in gate_set for lb in item.labels
    )
    if item_has_gate and not _human_gate_cleared(item):
        return f"human_decision_gate:{item.issue_id}"
    if lane is None:
        return ""
    lane_status = str(getattr(lane, "status", "") or "").strip().upper()
    if lane_status == "AWAIT_INTAKE":
        return "lane_await_intake"
    if lane_status == "NEEDS_USER":
        return "lane_needs_user"
    if not str(getattr(lane, "machine", "") or "").strip():
        wt = getattr(lane, "worktree_path", None)
        intake_q = _read_worktree_artifact_json(wt, "intake_questions.json")
        if intake_q:
            return "intake_questions_present"
        blocker = _read_worktree_artifact_json(wt, "blocker.json")
        if blocker and blocker.get("needs_human") is True:
            reason = str(blocker.get("reason") or blocker.get("message") or "").strip()
            return f"blocker_needs_human:{reason[:120]}" if reason else "blocker_needs_human"
    return ""


def _detect_manual_deploy_hold(
    item: DispatchItemRecord,
    release: Any | None,
) -> str:
    if release is None:
        return ""
    rel_status = str(getattr(release, "status", "") or "").strip().lower()
    rel_mode = _release_deploy_mode(release)
    eff_mode = item.deploy_mode.strip().lower() or rel_mode
    if rel_status == "await_deploy_approval" and eff_mode == "manual":
        rid = str(getattr(release, "release_id", "") or "")
        return f"manual_deploy_approval:{rid}" if rid else "manual_deploy_approval"
    if rel_status == "stage_on_hold" and eff_mode == "manual":
        rid = str(getattr(release, "release_id", "") or "")
        return f"manual_deploy_hold:{rid}" if rid else "manual_deploy_hold"
    return ""


def _map_dispatch_item_to_thinker_status(item: DispatchItemRecord) -> tuple[str, str | None]:
    st = item.status
    if st in ("waiting_deps", "pending", "leased"):
        return ("bead_created", None)
    if st == "running":
        return ("implementing", None)
    if st == "retry_backoff":
        return ("blocked", f"retry_backoff:{item.last_error[:180]}" if item.last_error else "retry_backoff")
    if st == "paused_human_decision":
        return ("blocked", item.pause_reason or "awaiting_human_decision")
    if st == "paused_manual_deploy":
        return ("deploying", item.pause_reason or "awaiting_manual_deploy_approval")
    if st == "dead_letter":
        return ("failed", item.dead_letter_reason or item.last_error or "dead_letter")
    if st == "completed":
        return ("done", None)
    if st == "cancelled":
        return ("cancelled", None)
    return ("bead_created", None)


class AutoDispatcher:
    """Durable, crash-safe autonomous dispatcher and multi-stage pipeline advancer."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        config: DispatcherConfig | None = None,
        config_path: Path | None = None,
        proactive_config: ProactiveConfig | None = None,
        discover_repos_fn: Callable[[], Sequence[Path]] | None = None,
        collect_beads_fn: Callable[[Sequence[Path]], Mapping[str, Any]] | None = None,
        labeled_reader_fn: Callable[[str | Path, str], Sequence[Any]] | None = None,
        bead_detail_fn: Callable[[Any], Mapping[str, Any] | None] | None = None,
        fleet_snapshots_fn: Callable[[], Sequence[Any]] | None = None,
        resolve_base_fn: Callable[[Path, str], Any] | None = None,
        spawn_fn: Callable[..., Any] | None = None,
        remote_spawn_fn: Callable[..., Any] | None = None,
        advance_lane_fn: Callable[[str], Any] | None = None,
        notify_fn: Callable[..., Any] | None = None,
        thinker_sync_fn: Callable[..., Any] | None = None,
        owner_id: str | None = None,
        max_host_lanes: int | None = None,
        max_held_lanes: int | None = None,
        now_fn: Callable[[], float] | None = None,
        dry_run: bool = False,
    ) -> None:
        self.ledger = ledger
        self._explicit_config = config
        self._config_path = config_path
        self._explicit_proactive_config = proactive_config
        self._discover_repos_fn = discover_repos_fn or discover_local_bead_repos
        self._collect_beads_fn = collect_beads_fn or (lambda repos: collect_local_beads(repos, use_cache=True))
        self._labeled_reader_fn = labeled_reader_fn
        self._bead_detail_fn = bead_detail_fn
        self._fleet_snapshots_fn = fleet_snapshots_fn or (lambda: ())
        self._resolve_base_fn = resolve_base_fn or resolve_origin_base
        self._spawn_fn = spawn_fn
        self._remote_spawn_fn = remote_spawn_fn
        self._advance_lane_fn = advance_lane_fn
        self._notify_fn = notify_fn
        self._thinker_sync_fn = thinker_sync_fn
        self._owner_id = owner_id
        self._max_host_lanes = max_host_lanes
        self._max_held_lanes = max_held_lanes
        self._now_fn = now_fn or time.time
        self.dry_run = bool(dry_run)

    def _config(self) -> DispatcherConfig:
        if self._explicit_config is not None:
            return self._explicit_config
        return load_dispatcher_config(self._config_path)

    def _effective_owner_id(self, cfg: DispatcherConfig) -> str:
        if self._owner_id:
            return self._owner_id
        if cfg.owner_id:
            return cfg.owner_id
        return f"{socket.gethostname()}:{os.getpid()}"

    def _effective_disabled_repos(self, cfg: DispatcherConfig) -> set[str]:
        disabled = {r.strip().lower() for r in cfg.disabled_repos if r.strip()}
        if cfg.inherit_proactive_disabled_repos:
            pcfg = self._explicit_proactive_config or load_proactive_config()
            disabled.update(r.strip().lower() for r in pcfg.disabled_repos if r.strip())
        return disabled

    def _emit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        lane_id: str | None = None,
    ) -> None:
        if self.dry_run or getattr(self.ledger, "read_only", False):
            return
        self.ledger.record_event(kind, payload, lane_id=lane_id or None)

    def _item_event_payload(
        self,
        item: DispatchItemRecord,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "item_key": item.item_key,
            "pipeline_id": item.pipeline_id,
            "stage_name": item.stage_name,
            "issue_id": item.issue_id,
            "repo": item.repo,
            "lane_id": item.lane_id,
            "status": item.status,
            "attempts": item.attempts,
            "reason": item.pause_reason or item.dead_letter_reason or item.last_error,
        }
        if extra:
            payload.update(extra)
        return payload

    def _sync_thinker(
        self,
        item: DispatchItemRecord,
        cfg: DispatcherConfig,
        *,
        now: float,
        impl_status: str | None = None,
        blocker_reason: str | None = None,
        notes: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        if not cfg.sync_thinker_progress or self._thinker_sync_fn is None or self.dry_run:
            return
        if not item.action_id and not item.issue_id:
            return
        default_status, default_blocker = _map_dispatch_item_to_thinker_status(item)
        eff_status = impl_status or default_status
        eff_blocker = blocker_reason if blocker_reason is not None else default_blocker
        eff_detail = dict(detail or {})
        eff_detail.setdefault(
            "dispatcher",
            {
                "item_key": item.item_key,
                "pipeline_id": item.pipeline_id,
                "stage_name": item.stage_name,
                "status": item.status,
                "attempts": item.attempts,
                "base_ref": item.base_ref,
                "base_sha": item.base_sha,
            },
        )
        try:
            res = self._thinker_sync_fn(
                action_id=item.action_id,
                bead_id=item.issue_id,
                impl_status=eff_status,
                lane_id=item.lane_id or None,
                blocker_reason=eff_blocker,
                notes=notes,
                detail=eff_detail,
                now=now,
            )
            if isinstance(res, Mapping) and res.get("applied"):
                self._emit(
                    "dispatcher_thinker_progress_synced",
                    self._item_event_payload(
                        item,
                        extra={
                            "action_id": str(res.get("action_id") or item.action_id),
                            "impl_status": eff_status,
                        },
                    ),
                    lane_id=item.lane_id or None,
                )
        except Exception:
            pass

    def _compute_backoff_s(self, cfg: DispatcherConfig, attempts: int) -> float:
        exp = max(0, int(attempts) - 1)
        return min(float(cfg.max_backoff_s), float(cfg.base_backoff_s) * (2**exp))

    def _record_failure(
        self,
        item: DispatchItemRecord,
        reason: str,
        cfg: DispatcherConfig,
        *,
        now: float,
        source_event: str = "dispatcher_spawn_failed",
    ) -> DispatchItemRecord:
        attempts = item.attempts + 1
        consec = item.consecutive_failures + 1
        max_att = max(1, int(item.max_attempts or cfg.max_attempts))
        clean_reason = str(reason or "dispatch_failed").strip()[:500]
        if attempts >= max_att:
            updated = self.ledger.update_dispatch_item(
                item.item_key,
                status="dead_letter",
                lease_owner="",
                lease_expires_at=0.0,
                attempts=attempts,
                consecutive_failures=consec,
                last_error=clean_reason,
                dead_letter_reason=clean_reason,
                dead_lettered_at=now,
                updated_at=now,
            )
            assert updated is not None
            dedupe_key = f"dispatcher:dead_letter:{item.item_key}"
            self.ledger.open_alert(
                f"Dispatcher dead-letter: {item.repo}:{item.issue_id}",
                body=(
                    f"AutoDispatcher exhausted {attempts}/{max_att} attempts for "
                    f"{item.item_key}: {clean_reason}"
                ),
                lane_id=item.lane_id or None,
                source="dispatcher_dead_letter",
                sound="error",
                issue_id=item.issue_id,
                repo=item.repo,
                repo_path=item.repo_path,
                machine=item.machine,
                dedupe_key=dedupe_key,
                now=now,
            )
            if self._notify_fn is not None and not self.dry_run:
                try:
                    self._notify_fn(
                        f"Dispatcher dead-letter: {item.issue_id}",
                        body=clean_reason,
                        sound="error",
                    )
                except Exception:
                    pass
            self._emit(
                "dispatcher_dead_letter",
                self._item_event_payload(updated, extra={"reason": clean_reason}),
                lane_id=updated.lane_id or None,
            )
            self._sync_thinker(
                updated,
                cfg,
                now=now,
                impl_status="failed",
                blocker_reason=clean_reason,
                notes=f"dispatcher:dead_letter ({attempts}/{max_att})",
            )
            return updated

        backoff_s = self._compute_backoff_s(cfg, attempts)
        next_attempt_at = now + backoff_s
        circuit_open_until = item.circuit_open_until
        circuit_opened = False
        if consec >= cfg.circuit_breaker_threshold:
            circuit_open_until = max(circuit_open_until, now + cfg.circuit_breaker_cooldown_s)
            circuit_opened = True
        updated = self.ledger.update_dispatch_item(
            item.item_key,
            status="retry_backoff",
            lease_owner="",
            lease_expires_at=0.0,
            attempts=attempts,
            consecutive_failures=consec,
            next_attempt_at=max(next_attempt_at, circuit_open_until),
            circuit_open_until=circuit_open_until,
            last_error=clean_reason,
            updated_at=now,
        )
        assert updated is not None
        self._emit(
            source_event,
            self._item_event_payload(
                updated,
                extra={
                    "reason": clean_reason,
                    "backoff_s": backoff_s,
                    "next_attempt_at": updated.next_attempt_at,
                },
            ),
            lane_id=updated.lane_id or None,
        )
        if circuit_opened:
            self._emit(
                "dispatcher_circuit_opened",
                self._item_event_payload(
                    updated,
                    extra={
                        "circuit_open_until": circuit_open_until,
                        "consecutive_failures": consec,
                    },
                ),
                lane_id=updated.lane_id or None,
            )
        self._sync_thinker(
            updated,
            cfg,
            now=now,
            impl_status="blocked",
            blocker_reason=f"retry_backoff:{clean_reason[:180]}",
            notes=f"dispatcher:retry_backoff ({attempts}/{max_att}, next={int(backoff_s)}s)",
        )
        return updated

    def register_pipeline(
        self,
        pipeline_id: str,
        *,
        title: str = "",
        repo: str = "",
        repo_path: str = "",
        source: str = "manual",
        epic_id: str = "",
        stages: Sequence[Mapping[str, Any]] = (),
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = self._now_fn() if now is None else float(now)
        cfg = self._config()
        pipeline = self.ledger.upsert_dispatch_pipeline(
            pipeline_id,
            title=title,
            repo=repo,
            repo_path=repo_path,
            source=source,
            status="pending",
            epic_id=epic_id,
            now=ts,
        )
        items: list[DispatchItemRecord] = []
        for idx, stage in enumerate(stages, start=1):
            issue_id = str(stage.get("issue_id") or "").strip()
            if not issue_id:
                continue
            s_repo = str(stage.get("repo") or repo).strip()
            s_repo_path = str(stage.get("repo_path") or repo_path).strip()
            item_key = canonical_dispatch_item_key(s_repo, issue_id, repo_path=s_repo_path)
            deps = tuple(str(d).strip() for d in (stage.get("depends_on") or ()) if str(d).strip())
            status = "waiting_deps" if deps else "pending"
            item = self.ledger.upsert_dispatch_item(
                item_key,
                issue_id=issue_id,
                repo=canonical_repo_name(s_repo, s_repo_path, ""),
                pipeline_id=pipeline.pipeline_id,
                stage_name=str(stage.get("stage_name") or stage.get("stage") or f"stage-{idx}"),
                stage_order=int(stage.get("stage_order") or idx),
                repo_path=s_repo_path,
                machine=str(stage.get("machine") or ""),
                title=str(stage.get("title") or ""),
                body=str(stage.get("body") or ""),
                labels=tuple(stage.get("labels") or ()),
                depends_on=deps,
                source=source,
                action_id=str(stage.get("action_id") or ""),
                status=status,
                priority=int(stage.get("priority", 2)),
                human_decision_gate=bool(stage.get("human_decision_gate", False)),
                deploy_mode=str(stage.get("deploy_mode") or ""),
                max_attempts=int(stage.get("max_attempts") or cfg.max_attempts),
                now=ts,
            )
            self._emit("dispatcher_enqueued", self._item_event_payload(item))
            items.append(item)
        recomputed = self.ledger.recompute_dispatch_pipeline_state(pipeline.pipeline_id, now=ts)
        return {
            "pipeline": (recomputed or pipeline).to_dict(),
            "items": [it.to_dict() for it in items],
        }

    def enqueue_item(
        self,
        *,
        repo: str,
        issue_id: str,
        repo_path: str = "",
        pipeline_id: str = "",
        stage_name: str = "",
        stage_order: int = 0,
        title: str = "",
        body: str = "",
        labels: Sequence[str] = (),
        depends_on: Sequence[str] = (),
        source: str = "manual",
        action_id: str = "",
        priority: int = 2,
        human_decision_gate: bool = False,
        deploy_mode: str = "",
        max_attempts: int | None = None,
        now: float | None = None,
    ) -> DispatchItemRecord:
        ts = self._now_fn() if now is None else float(now)
        cfg = self._config()
        norm_repo = canonical_repo_name(repo, repo_path, "")
        item_key = canonical_dispatch_item_key(norm_repo, issue_id, repo_path=repo_path)
        deps = tuple(str(d).strip() for d in depends_on if str(d).strip())
        if pipeline_id:
            self.ledger.upsert_dispatch_pipeline(
                pipeline_id,
                repo=norm_repo,
                repo_path=repo_path,
                source=source,
                status="pending",
                now=ts,
            )
        item = self.ledger.upsert_dispatch_item(
            item_key,
            issue_id=issue_id,
            repo=norm_repo,
            pipeline_id=pipeline_id,
            stage_name=stage_name,
            stage_order=stage_order,
            repo_path=repo_path,
            title=title,
            body=body,
            labels=labels,
            depends_on=deps,
            source=source,
            action_id=action_id,
            status="waiting_deps" if deps else "pending",
            priority=priority,
            human_decision_gate=human_decision_gate,
            deploy_mode=deploy_mode,
            max_attempts=max_attempts or cfg.max_attempts,
            now=ts,
        )
        self._emit("dispatcher_enqueued", self._item_event_payload(item))
        return item

    def resume_item(
        self,
        item_key: str,
        *,
        reason: str = "operator_resume",
        now: float | None = None,
    ) -> DispatchItemRecord | None:
        ts = self._now_fn() if now is None else float(now)
        item = self.ledger.get_dispatch_item(item_key)
        if item is None:
            return None
        next_status = "running" if item.lane_id else "pending"
        meta_update: dict[str, Any] = {
            "human_decision_approved": True,
            "human_decision_at": ts,
            "resumed_reason": reason,
        }
        updated = self.ledger.update_dispatch_item(
            item_key,
            status=next_status,
            pause_reason="",
            paused_at=None,
            meta_update=meta_update,
            updated_at=ts,
        )
        if updated is not None:
            self.ledger.resolve_alerts(
                dedupe_key=f"dispatcher:human_decision:{item_key}",
                resolved_by=reason,
            )
            self._emit(
                "dispatcher_resumed",
                self._item_event_payload(updated, extra={"reason": reason}),
                lane_id=updated.lane_id or None,
            )
            if updated.pipeline_id:
                self.ledger.recompute_dispatch_pipeline_state(updated.pipeline_id, now=ts)
        return updated

    def requeue_item(
        self,
        item_key: str,
        *,
        reset_attempts: bool = True,
        reason: str = "operator_requeue",
        now: float | None = None,
    ) -> DispatchItemRecord | None:
        ts = self._now_fn() if now is None else float(now)
        item = self.ledger.get_dispatch_item(item_key)
        if item is None:
            return None
        fields: dict[str, Any] = {
            "status": "pending",
            "lane_id": "",
            "lease_owner": "",
            "lease_expires_at": 0.0,
            "next_attempt_at": 0.0,
            "circuit_open_until": 0.0,
            "pause_reason": "",
            "paused_at": None,
            "last_error": "",
            "dead_letter_reason": "",
            "dead_lettered_at": None,
            "completed_at": None,
            "updated_at": ts,
            "meta_update": {"requeued_at": ts, "requeued_reason": reason},
        }
        if reset_attempts:
            fields["attempts"] = 0
            fields["consecutive_failures"] = 0
        updated = self.ledger.update_dispatch_item(item_key, **fields)
        if updated is not None:
            self.ledger.resolve_alerts(
                dedupe_key=f"dispatcher:dead_letter:{item_key}",
                resolved_by=reason,
            )
            self._emit(
                "dispatcher_resumed",
                self._item_event_payload(updated, extra={"reason": reason}),
            )
            if updated.pipeline_id:
                self.ledger.recompute_dispatch_pipeline_state(updated.pipeline_id, now=ts)
        return updated

    def _index_lanes_and_releases(
        self,
        all_lanes: Sequence[Any],
        all_releases: Sequence[Any],
    ) -> tuple[dict[str, Any], dict[tuple[str, str], Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        lanes_by_id: dict[str, Any] = {}
        lanes_by_repo_issue: dict[tuple[str, str], Any] = {}
        lanes_by_issue: dict[str, Any] = {}
        for lane in all_lanes:
            lid = str(getattr(lane, "lane_id", "") or "").strip()
            if lid:
                lanes_by_id[lid] = lane
            issue_id = str(getattr(lane, "issue_id", "") or "").strip()
            if not issue_id:
                continue
            status = str(getattr(lane, "status", "") or "").strip().upper()
            if status in _NON_SPAWNABLE_LANE_STATUSES:
                continue
            repo_name = canonical_repo_name(
                str(getattr(lane, "repo_name", "") or ""),
                str(getattr(lane, "repo_root", "") or ""),
                str(getattr(lane, "machine", "") or ""),
            )
            key = (repo_name, issue_id)
            prev = lanes_by_repo_issue.get(key)
            if prev is None or float(getattr(lane, "updated_at", 0.0) or 0.0) >= float(
                getattr(prev, "updated_at", 0.0) or 0.0
            ):
                lanes_by_repo_issue[key] = lane
            prev_i = lanes_by_issue.get(issue_id)
            if prev_i is None or float(getattr(lane, "updated_at", 0.0) or 0.0) >= float(
                getattr(prev_i, "updated_at", 0.0) or 0.0
            ):
                lanes_by_issue[issue_id] = lane

        releases_by_lane: dict[str, Any] = {}
        releases_by_issue: dict[str, Any] = {}
        for rel in all_releases:
            rel_updated = float(getattr(rel, "updated_at", 0.0) or 0.0)
            lid = str(getattr(rel, "lane_id", "") or "").strip()
            if lid:
                prev_r = releases_by_lane.get(lid)
                if prev_r is None or rel_updated >= float(getattr(prev_r, "updated_at", 0.0) or 0.0):
                    releases_by_lane[lid] = rel
            iid = str(getattr(rel, "issue_id", "") or "").strip()
            if iid:
                prev_ri = releases_by_issue.get(iid)
                if prev_ri is None or rel_updated >= float(getattr(prev_ri, "updated_at", 0.0) or 0.0):
                    releases_by_issue[iid] = rel
        return lanes_by_id, lanes_by_repo_issue, lanes_by_issue, releases_by_lane, releases_by_issue

    def _find_lane_for_item(
        self,
        item: DispatchItemRecord,
        lanes_by_id: Mapping[str, Any],
        lanes_by_repo_issue: Mapping[tuple[str, str], Any],
        lanes_by_issue: Mapping[str, Any],
    ) -> Any | None:
        if item.lane_id and item.lane_id in lanes_by_id:
            return lanes_by_id[item.lane_id]
        match = lanes_by_repo_issue.get((item.repo, item.issue_id))
        if match is not None:
            return match
        return lanes_by_issue.get(item.issue_id)

    def _find_release_for_item(
        self,
        item: DispatchItemRecord,
        lane: Any | None,
        releases_by_lane: Mapping[str, Any],
        releases_by_issue: Mapping[str, Any],
    ) -> Any | None:
        if lane is not None:
            lid = str(getattr(lane, "lane_id", "") or "").strip()
            if lid and lid in releases_by_lane:
                return releases_by_lane[lid]
        if item.lane_id and item.lane_id in releases_by_lane:
            return releases_by_lane[item.lane_id]
        return releases_by_issue.get(item.issue_id)

    def recover_expired_leases(
        self,
        *,
        cfg: DispatcherConfig | None = None,
        all_lanes: Sequence[Any] | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = self._now_fn() if now is None else float(now)
        eff_cfg = cfg or self._config()
        lanes_list = list(all_lanes) if all_lanes is not None else list(self.ledger.list_lanes(active_only=False))
        lanes_by_id, lanes_by_repo_issue, lanes_by_issue, _rl, _ri = self._index_lanes_and_releases(
            lanes_list,
            (),
        )
        recovered: list[dict[str, Any]] = []
        for item in self.ledger.list_expired_dispatch_leases(now=ts):
            lane = self._find_lane_for_item(item, lanes_by_id, lanes_by_repo_issue, lanes_by_issue)
            if lane is not None:
                lid = str(getattr(lane, "lane_id", "") or "")
                updated = self.ledger.update_dispatch_item(
                    item.item_key,
                    status="running",
                    lane_id=lid,
                    lease_owner="",
                    lease_expires_at=0.0,
                    updated_at=ts,
                )
                assert updated is not None
                self._emit(
                    "dispatcher_lease_recovered",
                    self._item_event_payload(
                        updated,
                        extra={"action": "attached_existing_lane", "lane_id": lid},
                    ),
                    lane_id=lid or None,
                )
                recovered.append(
                    {
                        "item_key": item.item_key,
                        "pipeline_id": item.pipeline_id,
                        "action": "attached_existing_lane",
                        "lane_id": lid,
                    }
                )
            else:
                updated = self._record_failure(
                    item,
                    f"lease_expired:{item.lease_owner or 'unknown'}",
                    eff_cfg,
                    now=ts,
                    source_event="dispatcher_lease_recovered",
                )
                recovered.append(
                    {
                        "item_key": item.item_key,
                        "pipeline_id": item.pipeline_id,
                        "action": updated.status,
                        "attempts": updated.attempts,
                    }
                )
        return recovered

    def _build_label_index(self, raw_labeled: Any) -> dict[tuple[str, str], list[str]]:
        out: dict[tuple[str, str], list[str]] = {}
        if not isinstance(raw_labeled, Mapping):
            return out
        for lbl_name, repo_map in raw_labeled.items():
            lbl = str(lbl_name or "").strip()
            if not lbl or not isinstance(repo_map, Mapping):
                continue
            for rpath, id_list in repo_map.items():
                if not rpath or not isinstance(id_list, (list, tuple, set)):
                    continue
                rpath_s = str(rpath)
                _, raw_rpath = split_machine_key(rpath_s)
                for raw_id in id_list:
                    iid = str(raw_id or "").strip()
                    if not iid:
                        continue
                    for path_key in dict.fromkeys((rpath_s, raw_rpath)):
                        bucket = out.setdefault((path_key, iid), [])
                        if lbl not in bucket:
                            bucket.append(lbl)
        return out

    def _candidate_from_entry(
        self,
        entry: Any,
        *,
        machine: str,
        labels_map: Mapping[tuple[str, str], Sequence[str]],
    ) -> ProactiveCandidate | None:
        issue_id = str(_get_field(entry, "id", "") or _get_field(entry, "issue_id", "") or "").strip()
        if not issue_id:
            return None
        repo_path = str(_get_field(entry, "repo_path", "") or "").strip()
        _, raw_repo_path = split_machine_key(repo_path)
        repo = str(_get_field(entry, "repo", "") or (Path(raw_repo_path).name if raw_repo_path else "")).strip()
        norm_repo = canonical_repo_name(repo, repo_path, machine)
        raw_labels = _get_field(entry, "labels", ()) or ()
        merged_labels = [str(x).strip() for x in raw_labels if str(x).strip()]
        for extra_lbl in (
            *labels_map.get((repo_path, issue_id), ()),
            *labels_map.get((raw_repo_path, issue_id), ()),
        ):
            if extra_lbl not in merged_labels:
                merged_labels.append(extra_lbl)
        raw_priority = _get_field(entry, "priority", 2)
        priority = int(raw_priority if raw_priority is not None else 2)
        raw_blocked = _get_field(entry, "blocked_by", ()) or ()
        return ProactiveCandidate(
            issue_id=issue_id,
            title=str(_get_field(entry, "title", "") or ""),
            priority=priority,
            status=str(_get_field(entry, "status", "") or ""),
            repo=norm_repo,
            repo_path=repo_path,
            machine=machine,
            labels=tuple(merged_labels),
            created_at=str(_get_field(entry, "created_at", "") or ""),
            updated_at=str(_get_field(entry, "updated_at", "") or ""),
            issue_type=str(_get_field(entry, "issue_type", "") or _get_field(entry, "type", "") or ""),
            description=str(_get_field(entry, "description", "") or _get_field(entry, "body", "") or ""),
            notes=str(_get_field(entry, "notes", "") or ""),
            blocked_by=tuple(str(x).strip() for x in raw_blocked if str(x).strip()),
            dependency_count=int(_get_field(entry, "dependency_count", 0) or 0),
        )

    def _collect_discovery_inputs(
        self,
        cfg: DispatcherConfig,
        fleet_snapshots: Sequence[Any],
    ) -> tuple[list[ProactiveCandidate], dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
        repos = list(self._discover_repos_fn())
        local_snap = dict(self._collect_beads_fn(repos) or {})
        closed_issues = merge_proactive_closed_issues(local_snap, fleet_snapshots)

        raw_local_labeled = local_snap.get("labeled_issues")
        local_labels_map = self._build_label_index(raw_local_labeled)
        provided_labels = (
            {str(k).strip().lower() for k in raw_local_labeled.keys()}
            if isinstance(raw_local_labeled, Mapping)
            else set()
        )
        local_repo_paths: dict[str, str] = {}
        local_scan_paths = [str(p).strip() for p in (local_snap.get("repo_paths") or ()) if str(p).strip()]
        for rpath in local_scan_paths:
            rname = canonical_repo_name("", rpath, "")
            if rname:
                local_repo_paths.setdefault(rname, rpath)
        reader = self._labeled_reader_fn
        missing_labels = [lbl for lbl in cfg.dispatch_labels if lbl.strip().lower() not in provided_labels]
        if local_scan_paths and missing_labels:
            for rpath in local_scan_paths:
                if reader is None and not Path(rpath).is_dir():
                    continue
                eff_reader = reader or list_labeled_ready_beads
                for lbl in missing_labels:
                    try:
                        found = eff_reader(rpath, lbl) or ()
                    except Exception:
                        continue
                    for b in found:
                        bid = str(_get_field(b, "id", "") or _get_field(b, "issue_id", "") or "").strip()
                        if not bid:
                            continue
                        bucket = local_labels_map.setdefault((rpath, bid), [])
                        if lbl not in bucket:
                            bucket.append(lbl)

        candidates: list[ProactiveCandidate] = []
        for entry in local_snap.get("beads") or local_snap.get("issues") or []:
            cand = self._candidate_from_entry(entry, machine="", labels_map=local_labels_map)
            if cand is None:
                continue
            if cand.repo_path:
                local_repo_paths.setdefault(cand.repo, cand.repo_path)
            candidates.append(cand)

        for snap in fleet_snapshots:
            if not getattr(snap, "ok", False):
                continue
            mach = str(getattr(snap, "machine", "") or "").strip()
            beads_data = getattr(snap, "beads_snapshot", None) or getattr(snap, "beads", None) or {}
            if not isinstance(beads_data, Mapping):
                continue
            remote_labels_map = self._build_label_index(beads_data.get("labeled_issues"))
            for entry in beads_data.get("beads") or beads_data.get("issues") or []:
                cand = self._candidate_from_entry(entry, machine=mach, labels_map=remote_labels_map)
                if cand is None:
                    continue
                candidates.append(cand)

        known_statuses: dict[str, str] = {}
        for cand in candidates:
            if cand.status.strip():
                known_statuses[cand.dedupe_key()] = cand.status.strip().lower()

        thinker_actions_by_bead: dict[str, str] = {}
        if hasattr(self.ledger, "list_thinker_watch_items"):
            try:
                for tw in self.ledger.list_thinker_watch_items(item_type="bead_action", limit=500):
                    if tw.bead_id and tw.action_id:
                        thinker_actions_by_bead[tw.bead_id] = tw.action_id
            except Exception:
                pass

        return candidates, closed_issues, known_statuses, thinker_actions_by_bead, local_repo_paths

    def _dependencies_open(
        self,
        depends_on: Sequence[str],
        *,
        repo: str,
        items_by_key: Mapping[str, DispatchItemRecord],
        items_by_issue: Mapping[str, DispatchItemRecord],
        closed_issues: Mapping[str, str],
        known_statuses: Mapping[str, str],
    ) -> list[str]:
        open_deps: list[str] = []
        for raw_dep in depends_on:
            dep = str(raw_dep).strip()
            if not dep:
                continue
            dep_key = dep if ":" in dep else f"{repo}:{dep}"
            dep_issue = dep.split(":", 1)[1] if ":" in dep else dep
            tracked = items_by_key.get(dep_key) or items_by_issue.get(dep_issue)
            if tracked is not None:
                if tracked.status != "completed":
                    open_deps.append(dep)
                continue
            if dep_key in closed_issues or dep_issue in closed_issues:
                continue
            k_status = known_statuses.get(dep_key) or known_statuses.get(dep_issue) or ""
            if k_status in _TERMINAL_BEAD_STATUSES:
                continue
            open_deps.append(dep)
        return open_deps

    def _compute_host_headroom(
        self,
        cfg: DispatcherConfig,
        all_lanes: Sequence[Any],
        active_dispatched_count: int,
        fleet_snapshots: Sequence[Any],
    ) -> tuple[int, dict[str, int]]:
        local_active = 0
        local_held = 0
        worker_active: dict[str, int] = {}
        worker_held: dict[str, int] = {}
        for lane in all_lanes:
            st = str(getattr(lane, "status", "") or "").strip().upper()
            if st in ("DONE", "CLEANED", "CANCELLED"):
                continue
            mach = str(getattr(lane, "machine", "") or "").strip()
            if mach:
                if st == "HELD":
                    worker_held[mach] = worker_held.get(mach, 0) + 1
                else:
                    worker_active[mach] = worker_active.get(mach, 0) + 1
            else:
                if st == "HELD":
                    local_held += 1
                else:
                    local_active += 1

        max_local_lanes = (
            self._max_host_lanes if self._max_host_lanes is not None else cfg.default_max_lanes_per_host
        )
        max_local_held = (
            self._max_held_lanes if self._max_held_lanes is not None else cfg.default_max_held_lanes
        )
        local_slots = max(0, max_local_lanes - local_active) if local_held < max_local_held else 0
        worker_slots: dict[str, int] = {}
        for snap in fleet_snapshots:
            if not getattr(snap, "ok", False):
                continue
            mach = str(getattr(snap, "machine", "") or "").strip()
            if not mach:
                continue
            cap = int(getattr(snap, "max_lanes", cfg.default_max_lanes_per_host) or cfg.default_max_lanes_per_host)
            held_cap = int(getattr(snap, "max_held_lanes", cfg.default_max_held_lanes) or cfg.default_max_held_lanes)
            if worker_held.get(mach, 0) >= held_cap:
                worker_slots[mach] = 0
            else:
                worker_slots[mach] = max(0, cap - worker_active.get(mach, 0))

        global_cap = max(0, cfg.max_concurrent_lanes - active_dispatched_count)
        total_fleet_slots = local_slots + sum(worker_slots.values())
        return min(global_cap, total_fleet_slots), {"": local_slots, **worker_slots}

    def _spawn_item(
        self,
        item: DispatchItemRecord,
        cfg: DispatcherConfig,
        *,
        target_machine: str,
        local_repo_path: str = "",
        now: float,
    ) -> DispatchItemRecord:
        if target_machine:
            if self._remote_spawn_fn is None:
                raise RuntimeError(f"remote_spawn_fn_not_configured:{target_machine}")
            _, raw_remote_path = split_machine_key(item.repo_path)
            res = self._remote_spawn_fn(
                machine=target_machine,
                repo_path=raw_remote_path or item.repo_path,
                repo=item.repo,
                issue_id=item.issue_id,
                title=item.title,
                body=item.body,
                labels=item.labels,
            )
            if isinstance(res, Mapping):
                lane_id = str(res.get("lane_id") or "")
                base_ref = str(res.get("base_ref") or "")
                base_sha = str(res.get("base_sha") or "")
                freshness = dict(res.get("git_freshness") or {})
            else:
                lane_id = str(getattr(res, "lane_id", "") or "")
                base_ref = str(getattr(res, "base_ref", "") or "")
                base_sha = str(getattr(res, "base_sha", "") or "")
                freshness = {}
            if not lane_id:
                raise RuntimeError("remote_spawn_returned_no_lane_id")
            updated = self.ledger.update_dispatch_item(
                item.item_key,
                status="running",
                lane_id=lane_id,
                machine=target_machine,
                base_ref=base_ref,
                base_sha=base_sha,
                git_freshness=freshness,
                lease_owner="",
                lease_expires_at=0.0,
                consecutive_failures=0,
                last_error="",
                updated_at=now,
            )
            assert updated is not None
            return updated

        eff_local_path = (local_repo_path or item.repo_path).strip()
        if not eff_local_path:
            raise RuntimeError(f"missing_repo_path:{item.repo}")
        repo_root = Path(eff_local_path)
        default_branch = _detect_default_branch(repo_root) if repo_root.is_dir() else "main"
        base_res = self._resolve_base_fn(repo_root, default_branch)
        freshness_dict = base_res.to_dict() if hasattr(base_res, "to_dict") else dict(base_res or {})
        fetch_attempted = bool(freshness_dict.get("fetch_attempted"))
        fetch_ok = freshness_dict.get("fetch_ok")
        fallback_used = bool(freshness_dict.get("fallback_used"))
        if cfg.require_origin_fresh and fetch_attempted and (fetch_ok is not True or fallback_used):
            err = str(freshness_dict.get("fetch_error") or freshness_dict.get("warning") or "origin_fetch_failed")
            raise RuntimeError(f"origin_fetch_failed:{err}")

        base_ref = str(freshness_dict.get("base_ref") or "")
        base_sha = str(freshness_dict.get("base_sha") or "")
        if self._spawn_fn is None:
            raise RuntimeError("spawn_fn_not_configured")
        lane = self._spawn_fn(
            repo_root,
            item.issue_id,
            title=item.title,
            body=item.body,
            labels=item.labels,
        )
        lane_id = str(getattr(lane, "lane_id", "") or (lane.get("lane_id") if isinstance(lane, Mapping) else "") or "")
        if not lane_id:
            raise RuntimeError("spawn_returned_no_lane_id")
        updated = self.ledger.update_dispatch_item(
            item.item_key,
            status="running",
            lane_id=lane_id,
            machine="",
            base_ref=base_ref,
            base_sha=base_sha,
            git_freshness=freshness_dict,
            lease_owner="",
            lease_expires_at=0.0,
            consecutive_failures=0,
            last_error="",
            updated_at=now,
        )
        assert updated is not None
        return updated

    def tick(
        self,
        *,
        force: bool = False,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        eff_dry = self.dry_run if dry_run is None else bool(dry_run)
        cfg = self._config()
        if not force and (not cfg.enabled or cfg.paused):
            return {
                "ok": True,
                "skipped": True,
                "reason": "disabled" if not cfg.enabled else "paused",
                "spawned": [],
                "advanced": [],
                "completed": [],
                "paused": [],
                "dead_lettered": [],
                "recovered": [],
            }

        now = self._now_fn()
        owner = self._effective_owner_id(cfg)
        fleet_snapshots = list(self._fleet_snapshots_fn() or ())
        all_lanes = list(self.ledger.list_lanes(active_only=False))
        for snap in fleet_snapshots:
            if getattr(snap, "ok", False):
                all_lanes.extend(getattr(snap, "lanes", ()) or ())
        all_releases = list(self.ledger.list_releases(active_only=False, limit=500))
        for snap in fleet_snapshots:
            if getattr(snap, "ok", False):
                all_releases.extend(getattr(snap, "releases", ()) or ())

        prev_pipeline_status = {
            p.pipeline_id: p.status for p in self.ledger.list_dispatch_pipelines(limit=500)
        }
        affected_pipelines: set[str] = set()
        recovered = self.recover_expired_leases(cfg=cfg, all_lanes=all_lanes, now=now)
        for rec in recovered:
            rec_pid = str(rec.get("pipeline_id") or "").strip()
            if rec_pid:
                affected_pipelines.add(rec_pid)

        lanes_by_id, lanes_by_repo_issue, lanes_by_issue, releases_by_lane, releases_by_issue = (
            self._index_lanes_and_releases(all_lanes, all_releases)
        )

        candidates, closed_issues, known_statuses, thinker_actions, local_repo_paths = self._collect_discovery_inputs(
            cfg,
            fleet_snapshots,
        )
        registered_pids = set(prev_pipeline_status)
        disabled_repos = self._effective_disabled_repos(cfg)
        allow_repos = {r.strip().lower() for r in cfg.allow_repos if r.strip()}

        deduped = dedupe_proactive_candidates(candidates, closed_issues=closed_issues)
        discovered_count = 0
        for cand in deduped:
            if not is_pipeline_eligible_bead(cand, cfg, registered_pipeline_ids=registered_pids):
                continue
            norm_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
            if norm_repo.lower() in disabled_repos:
                continue
            if allow_repos and norm_repo.lower() not in allow_repos:
                continue
            item_key = canonical_dispatch_item_key(norm_repo, cand.issue_id, repo_path=cand.repo_path, machine=cand.machine)
            existing = self.ledger.get_dispatch_item(item_key)
            meta = extract_pipeline_metadata(cand)
            open_blockers = extract_open_blocking_dependencies(
                cand,
                known_statuses=known_statuses,
                closed_issues=closed_issues,
            )
            deps = tuple(dict.fromkeys([*meta["depends_on"], *open_blockers]))
            if meta["pipeline_id"] and not eff_dry:
                self.ledger.upsert_dispatch_pipeline(
                    meta["pipeline_id"],
                    repo=norm_repo,
                    repo_path=cand.repo_path,
                    source="thinker" if cand.issue_id in thinker_actions else "bead",
                    status="pending",
                    now=now,
                )
                registered_pids.add(meta["pipeline_id"])
                affected_pipelines.add(meta["pipeline_id"])

            if existing is None:
                if eff_dry:
                    discovered_count += 1
                    continue
                created = self.ledger.upsert_dispatch_item(
                    item_key,
                    issue_id=cand.issue_id,
                    repo=norm_repo,
                    pipeline_id=meta["pipeline_id"],
                    stage_name=meta["stage_name"],
                    stage_order=meta["stage_order"],
                    repo_path=cand.repo_path,
                    machine=cand.machine,
                    title=cand.title,
                    body=cand.description,
                    labels=meta["labels"],
                    depends_on=deps,
                    source="thinker" if cand.issue_id in thinker_actions else "bead",
                    action_id=thinker_actions.get(cand.issue_id, ""),
                    status="waiting_deps" if deps else "pending",
                    priority=cand.priority,
                    human_decision_gate=meta["human_decision_gate"],
                    deploy_mode=meta["deploy_mode"],
                    max_attempts=cfg.max_attempts,
                    now=now,
                )
                self._emit("dispatcher_enqueued", self._item_event_payload(created))
                discovered_count += 1
                if created.pipeline_id:
                    affected_pipelines.add(created.pipeline_id)
            else:
                if not eff_dry:
                    upd_fields: dict[str, Any] = {}
                    if cand.repo_path and not existing.repo_path:
                        upd_fields["repo_path"] = cand.repo_path
                    if cand.issue_id in thinker_actions and not existing.action_id:
                        upd_fields["action_id"] = thinker_actions[cand.issue_id]
                    if deps and existing.status in ("waiting_deps", "pending"):
                        upd_fields["depends_on"] = tuple(dict.fromkeys([*existing.depends_on, *deps]))
                    if meta["pipeline_id"] and not existing.pipeline_id:
                        upd_fields["pipeline_id"] = meta["pipeline_id"]
                    if meta["deploy_mode"] and not existing.deploy_mode:
                        upd_fields["deploy_mode"] = meta["deploy_mode"]
                    if upd_fields:
                        self.ledger.update_dispatch_item(item_key, **upd_fields)

        all_items = self.ledger.list_dispatch_items(limit=1000)
        items_by_key = {it.item_key: it for it in all_items}
        items_by_issue: dict[str, DispatchItemRecord] = {}
        for it in all_items:
            items_by_issue.setdefault(it.issue_id, it)

        advanced: list[dict[str, Any]] = []
        completed: list[dict[str, Any]] = []
        paused: list[dict[str, Any]] = []
        dead_lettered: list[dict[str, Any]] = []
        spawned: list[dict[str, Any]] = []
        errors: list[str] = []

        for item in list(all_items):
            if item.status in TERMINAL_DISPATCH_STATUSES:
                continue
            lane = self._find_lane_for_item(item, lanes_by_id, lanes_by_repo_issue, lanes_by_issue)
            release = self._find_release_for_item(item, lane, releases_by_lane, releases_by_issue)
            lane_status = str(getattr(lane, "status", "") or "").strip().upper() if lane is not None else ""
            rel_status = str(getattr(release, "status", "") or "").strip().lower() if release is not None else ""
            rel_id = str(getattr(release, "release_id", "") or "") if release is not None else ""

            if item.status in ("running", "paused_human_decision", "paused_manual_deploy"):
                human_reason = _detect_human_decision_gate(
                    item,
                    lane,
                    human_gate_labels=cfg.human_gate_labels,
                )
                manual_deploy_reason = _detect_manual_deploy_hold(item, release)

                if human_reason:
                    if item.status != "paused_human_decision" and not eff_dry:
                        upd = self.ledger.update_dispatch_item(
                            item.item_key,
                            status="paused_human_decision",
                            lane_id=str(getattr(lane, "lane_id", "") or item.lane_id),
                            release_id=rel_id or item.release_id,
                            pause_reason=human_reason,
                            paused_at=now,
                            updated_at=now,
                        )
                        assert upd is not None
                        self.ledger.open_alert(
                            f"HUMAN_DECISION required: {item.repo}:{item.issue_id}",
                            body=f"AutoDispatcher paused {item.item_key}: {human_reason}",
                            lane_id=upd.lane_id or None,
                            source="dispatcher_human_decision",
                            sound="request",
                            issue_id=item.issue_id,
                            repo=item.repo,
                            repo_path=item.repo_path,
                            machine=item.machine,
                            dedupe_key=f"dispatcher:human_decision:{item.item_key}",
                            now=now,
                        )
                        self._emit(
                            "dispatcher_paused_human_decision",
                            self._item_event_payload(upd, extra={"reason": human_reason}),
                            lane_id=upd.lane_id or None,
                        )
                        self._sync_thinker(
                            upd,
                            cfg,
                            now=now,
                            impl_status="blocked",
                            blocker_reason=human_reason,
                            notes=f"dispatcher:paused_human_decision ({human_reason})",
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        paused.append({"item_key": upd.item_key, "status": upd.status, "reason": human_reason})
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                    continue

                if manual_deploy_reason:
                    if item.status != "paused_manual_deploy" and not eff_dry:
                        upd = self.ledger.update_dispatch_item(
                            item.item_key,
                            status="paused_manual_deploy",
                            lane_id=str(getattr(lane, "lane_id", "") or item.lane_id),
                            release_id=rel_id or item.release_id,
                            pause_reason=manual_deploy_reason,
                            paused_at=now,
                            updated_at=now,
                        )
                        assert upd is not None
                        self._emit(
                            "dispatcher_paused_manual_deploy",
                            self._item_event_payload(
                                upd,
                                extra={"release_id": rel_id, "reason": manual_deploy_reason},
                            ),
                            lane_id=upd.lane_id or None,
                        )
                        self._sync_thinker(
                            upd,
                            cfg,
                            now=now,
                            impl_status="deploying",
                            blocker_reason=manual_deploy_reason,
                            notes=f"dispatcher:paused_manual_deploy ({manual_deploy_reason})",
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        paused.append({"item_key": upd.item_key, "status": upd.status, "reason": manual_deploy_reason})
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                    continue

                if item.status in PAUSED_DISPATCH_STATUSES and not eff_dry:
                    next_st = "running" if (lane is not None or item.lane_id) else "pending"
                    upd = self.ledger.update_dispatch_item(
                        item.item_key,
                        status=next_st,
                        pause_reason="",
                        paused_at=None,
                        release_id=rel_id or item.release_id,
                        updated_at=now,
                    )
                    assert upd is not None
                    self.ledger.resolve_alerts(
                        dedupe_key=f"dispatcher:human_decision:{item.item_key}",
                        resolved_by="gate_cleared",
                    )
                    self._emit(
                        "dispatcher_resumed",
                        self._item_event_payload(upd, extra={"reason": "gate_cleared"}),
                        lane_id=upd.lane_id or None,
                    )
                    item = upd
                    items_by_key[item.item_key] = item
                    items_by_issue[item.issue_id] = item
                    if item.pipeline_id:
                        affected_pipelines.add(item.pipeline_id)

                is_closed_bead = (
                    f"{item.repo}:{item.issue_id}" in closed_issues
                    or item.issue_id in closed_issues
                )
                release_settled = release is None or rel_status in _TERMINAL_RELEASE_SETTLED
                release_failed = release is not None and rel_status in _TERMINAL_RELEASE_FAILED

                if release_failed and not eff_dry:
                    upd = self._record_failure(
                        item,
                        f"release_failed:{rel_status}:{rel_id}",
                        cfg,
                        now=now,
                    )
                    items_by_key[upd.item_key] = upd
                    items_by_issue[upd.issue_id] = upd
                    if upd.status == "dead_letter":
                        dead_lettered.append({"item_key": upd.item_key, "reason": upd.dead_letter_reason})
                    if upd.pipeline_id:
                        affected_pipelines.add(upd.pipeline_id)
                    continue

                if lane_status == "CANCELLED":
                    if not eff_dry:
                        upd = self.ledger.update_dispatch_item(
                            item.item_key,
                            status="cancelled",
                            lane_id=str(getattr(lane, "lane_id", "") or item.lane_id),
                            release_id=rel_id or item.release_id,
                            pause_reason="",
                            paused_at=None,
                            completed_at=now,
                            updated_at=now,
                        )
                        assert upd is not None
                        self._emit(
                            "dispatcher_stage_advanced",
                            self._item_event_payload(
                                upd,
                                extra={"action": "lane_cancelled", "lane_status": lane_status},
                            ),
                            lane_id=upd.lane_id or None,
                        )
                        self._sync_thinker(
                            upd,
                            cfg,
                            now=now,
                            impl_status="cancelled",
                            blocker_reason=None,
                            notes="dispatcher:cancelled (lane_cancelled)",
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                    continue

                if lane_status in ("FAILED", "BLOCKED_LANE"):
                    if not eff_dry:
                        lid = str(getattr(lane, "lane_id", "") or item.lane_id)
                        upd = self._record_failure(
                            item,
                            f"lane_{lane_status.lower()}:{lid}",
                            cfg,
                            now=now,
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        if upd.status == "dead_letter":
                            dead_lettered.append({"item_key": upd.item_key, "reason": upd.dead_letter_reason})
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                    continue

                if (
                    lane_status == "CLEANED"
                    or (lane_status == "DONE" and release_settled)
                    or (lane is None and is_closed_bead and release_settled)
                ):
                    if not eff_dry:
                        upd = self.ledger.update_dispatch_item(
                            item.item_key,
                            status="completed",
                            lane_id=str(getattr(lane, "lane_id", "") or item.lane_id),
                            release_id=rel_id or item.release_id,
                            pause_reason="",
                            paused_at=None,
                            completed_at=now,
                            updated_at=now,
                        )
                        assert upd is not None
                        self._emit(
                            "dispatcher_stage_advanced",
                            self._item_event_payload(
                                upd,
                                extra={"action": "stage_completed", "lane_status": lane_status},
                            ),
                            lane_id=upd.lane_id or None,
                        )
                        self._sync_thinker(
                            upd,
                            cfg,
                            now=now,
                            impl_status="done",
                            blocker_reason=None,
                            notes=f"dispatcher:completed ({lane_status or 'bead_closed'})",
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        completed.append({"item_key": upd.item_key, "pipeline_id": upd.pipeline_id})
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                    continue

                if cfg.auto_advance_lanes and lane is not None and self._advance_lane_fn is not None:
                    artifact = _lane_artifact_ready_to_advance(lane)
                    if artifact and not eff_dry:
                        lid = str(getattr(lane, "lane_id", "") or "")
                        try:
                            self._advance_lane_fn(lid)
                            self._emit(
                                "dispatcher_stage_advanced",
                                self._item_event_payload(
                                    item,
                                    extra={
                                        "action": "in_lane_advance",
                                        "artifact": artifact,
                                        "stage": str(getattr(lane, "stage", "") or ""),
                                    },
                                ),
                                lane_id=lid,
                            )
                            advanced.append({"item_key": item.item_key, "lane_id": lid, "artifact": artifact})
                        except Exception as exc:
                            errors.append(f"advance_error:{lid}:{exc}")
                continue

            if item.status == "retry_backoff":
                if now >= item.next_attempt_at and now >= item.circuit_open_until and not eff_dry:
                    upd = self.ledger.update_dispatch_item(
                        item.item_key,
                        status="pending",
                        updated_at=now,
                    )
                    if upd is not None:
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                continue

        for item in list(items_by_key.values()):
            if item.status != "waiting_deps":
                continue
            open_deps = self._dependencies_open(
                item.depends_on,
                repo=item.repo,
                items_by_key=items_by_key,
                items_by_issue=items_by_issue,
                closed_issues=closed_issues,
                known_statuses=known_statuses,
            )
            if not open_deps and not eff_dry:
                upd = self.ledger.update_dispatch_item(
                    item.item_key,
                    status="pending",
                    updated_at=now,
                )
                if upd is not None:
                    self._emit(
                        "dispatcher_stage_advanced",
                        self._item_event_payload(
                            upd,
                            extra={"action": "dependencies_unblocked"},
                        ),
                    )
                    items_by_key[upd.item_key] = upd
                    items_by_issue[upd.issue_id] = upd
                    if upd.pipeline_id:
                        affected_pipelines.add(upd.pipeline_id)

        pending_items = [
            it
            for it in items_by_key.values()
            if it.status == "pending" and now >= it.next_attempt_at and now >= it.circuit_open_until
        ]
        pending_items.sort(key=lambda x: (x.priority, x.stage_order, x.created_at, x.item_key))

        spawn_queue: list[DispatchItemRecord] = []
        for item in pending_items:
            existing_lane = self._find_lane_for_item(item, lanes_by_id, lanes_by_repo_issue, lanes_by_issue)
            existing_status = str(getattr(existing_lane, "status", "") or "").strip().upper() if existing_lane is not None else ""
            if existing_lane is not None and existing_status != "CANCELLED":
                lid = str(getattr(existing_lane, "lane_id", "") or "")
                if not eff_dry:
                    if existing_status in ("FAILED", "BLOCKED_LANE") and item.lane_id == lid:
                        upd = self._record_failure(
                            item,
                            f"lane_{existing_status.lower()}:{lid}",
                            cfg,
                            now=now,
                        )
                        items_by_key[upd.item_key] = upd
                        items_by_issue[upd.issue_id] = upd
                        if upd.status == "dead_letter":
                            dead_lettered.append({"item_key": upd.item_key, "reason": upd.dead_letter_reason})
                        if upd.pipeline_id:
                            affected_pipelines.add(upd.pipeline_id)
                        continue
                    upd = self.ledger.update_dispatch_item(
                        item.item_key,
                        status="running",
                        lane_id=lid,
                        lease_owner="",
                        lease_expires_at=0.0,
                        updated_at=now,
                    )
                    assert upd is not None
                    self._emit(
                        "dispatcher_lease_recovered",
                        self._item_event_payload(
                            upd,
                            extra={"action": "attached_existing_lane", "lane_id": lid},
                        ),
                        lane_id=lid or None,
                    )
                    items_by_key[upd.item_key] = upd
                    items_by_issue[upd.issue_id] = upd
                    if upd.pipeline_id:
                        affected_pipelines.add(upd.pipeline_id)
                continue

            is_closed_bead = (
                f"{item.repo}:{item.issue_id}" in closed_issues
                or item.issue_id in closed_issues
            )
            if is_closed_bead:
                if not eff_dry:
                    k_status = known_statuses.get(item.item_key) or known_statuses.get(item.issue_id) or ""
                    term_status = "cancelled" if k_status in ("cancelled", "canceled") else "completed"
                    upd = self.ledger.update_dispatch_item(
                        item.item_key,
                        status=term_status,
                        lease_owner="",
                        lease_expires_at=0.0,
                        pause_reason="",
                        paused_at=None,
                        completed_at=now,
                        updated_at=now,
                    )
                    assert upd is not None
                    self._emit(
                        "dispatcher_stage_advanced",
                        self._item_event_payload(
                            upd,
                            extra={"action": "bead_already_closed", "terminal_status": term_status},
                        ),
                    )
                    self._sync_thinker(
                        upd,
                        cfg,
                        now=now,
                        impl_status="cancelled" if term_status == "cancelled" else "done",
                        blocker_reason=None,
                        notes=f"dispatcher:{term_status} (bead_already_closed)",
                    )
                    items_by_key[upd.item_key] = upd
                    items_by_issue[upd.issue_id] = upd
                    if term_status == "completed":
                        completed.append({"item_key": upd.item_key, "pipeline_id": upd.pipeline_id})
                    if upd.pipeline_id:
                        affected_pipelines.add(upd.pipeline_id)
                continue

            spawn_queue.append(item)

        active_dispatched = sum(
            1 for it in items_by_key.values() if it.status in ("leased", "running")
        )
        headroom, host_slots = self._compute_host_headroom(
            cfg,
            all_lanes,
            active_dispatched,
            fleet_snapshots,
        )

        for item in spawn_queue:
            if headroom <= 0:
                break
            if item.repo.lower() in disabled_repos:
                continue
            if allow_repos and item.repo.lower() not in allow_repos:
                continue
            open_deps = self._dependencies_open(
                item.depends_on,
                repo=item.repo,
                items_by_key=items_by_key,
                items_by_issue=items_by_issue,
                closed_issues=closed_issues,
                known_statuses=known_statuses,
            )
            if open_deps:
                if not eff_dry:
                    self.ledger.update_dispatch_item(item.item_key, status="waiting_deps", updated_at=now)
                continue

            human_reason = _detect_human_decision_gate(
                item,
                None,
                human_gate_labels=cfg.human_gate_labels,
            )
            if human_reason:
                if not eff_dry:
                    upd = self.ledger.update_dispatch_item(
                        item.item_key,
                        status="paused_human_decision",
                        pause_reason=human_reason,
                        paused_at=now,
                        updated_at=now,
                    )
                    assert upd is not None
                    self.ledger.open_alert(
                        f"HUMAN_DECISION required: {item.repo}:{item.issue_id}",
                        body=f"AutoDispatcher paused {item.item_key} before spawn: {human_reason}",
                        source="dispatcher_human_decision",
                        sound="request",
                        issue_id=item.issue_id,
                        repo=item.repo,
                        repo_path=item.repo_path,
                        machine=item.machine,
                        dedupe_key=f"dispatcher:human_decision:{item.item_key}",
                        now=now,
                    )
                    self._emit(
                        "dispatcher_paused_human_decision",
                        self._item_event_payload(upd, extra={"reason": human_reason}),
                    )
                    self._sync_thinker(
                        upd,
                        cfg,
                        now=now,
                        impl_status="blocked",
                        blocker_reason=human_reason,
                        notes=f"dispatcher:paused_human_decision ({human_reason})",
                    )
                    paused.append({"item_key": upd.item_key, "status": upd.status, "reason": human_reason})
                    if upd.pipeline_id:
                        affected_pipelines.add(upd.pipeline_id)
                continue

            path_machine, raw_item_path = split_machine_key(item.repo_path)
            eff_item_machine = (item.machine or path_machine or "").strip()
            bare_repo = canonical_repo_name(item.repo, raw_item_path, "")
            local_fallback_path = (
                raw_item_path
                if (not eff_item_machine and raw_item_path)
                else (local_repo_paths.get(item.repo, "") or local_repo_paths.get(bare_repo, ""))
            )
            has_local_repo = bool(local_fallback_path and Path(local_fallback_path).is_dir()) if eff_item_machine else bool(local_fallback_path)

            target_machine = ""
            selected_local_path = ""
            if eff_item_machine:
                if host_slots.get(eff_item_machine, 0) > 0:
                    target_machine = eff_item_machine
                elif host_slots.get("", 0) > 0 and has_local_repo:
                    target_machine = ""
                    selected_local_path = local_fallback_path
                else:
                    continue
            elif host_slots.get("", 0) > 0 and has_local_repo:
                target_machine = ""
                selected_local_path = local_fallback_path
            else:
                avail_workers = [m for m, slots in host_slots.items() if m and slots > 0]
                if not avail_workers:
                    continue
                target_machine = sorted(avail_workers)[0]

            if eff_dry:
                spawned.append({"item_key": item.item_key, "dry_run": True, "machine": target_machine})
                headroom -= 1
                host_slots[target_machine] = max(0, host_slots.get(target_machine, 0) - 1)
                continue

            leased = self.ledger.acquire_dispatch_lease(
                item.item_key,
                owner=owner,
                lease_seconds=cfg.lease_seconds,
                now=now,
            )
            if leased is None:
                continue
            self._emit(
                "dispatcher_lease_acquired",
                self._item_event_payload(leased, extra={"lease_owner": owner}),
            )
            try:
                upd = self._spawn_item(
                    leased,
                    cfg,
                    target_machine=target_machine,
                    local_repo_path=selected_local_path,
                    now=now,
                )
                self._emit(
                    "dispatcher_spawned",
                    self._item_event_payload(
                        upd,
                        extra={
                            "base_ref": upd.base_ref,
                            "base_sha": upd.base_sha,
                            "git_freshness_source": str(upd.git_freshness.get("source") or ""),
                            "machine": target_machine,
                        },
                    ),
                    lane_id=upd.lane_id or None,
                )
                self._sync_thinker(
                    upd,
                    cfg,
                    now=now,
                    impl_status="implementing",
                    blocker_reason=None,
                    notes=f"dispatcher:spawned ({upd.lane_id})",
                )
                spawned.append(
                    {
                        "item_key": upd.item_key,
                        "lane_id": upd.lane_id,
                        "machine": target_machine,
                        "base_ref": upd.base_ref,
                        "base_sha": upd.base_sha,
                    }
                )
                headroom -= 1
                host_slots[target_machine] = max(0, host_slots.get(target_machine, 0) - 1)
                if upd.pipeline_id:
                    affected_pipelines.add(upd.pipeline_id)
            except Exception as exc:
                upd = self._record_failure(leased, f"{type(exc).__name__}: {exc}", cfg, now=now)
                errors.append(f"spawn_error:{leased.item_key}:{exc}")
                if upd.status == "dead_letter":
                    dead_lettered.append({"item_key": upd.item_key, "reason": upd.dead_letter_reason})
                if upd.pipeline_id:
                    affected_pipelines.add(upd.pipeline_id)

        pipelines_completed: list[str] = []
        if not eff_dry:
            for pid in sorted(affected_pipelines):
                if not pid:
                    continue
                prev_st = prev_pipeline_status.get(pid, "")
                recomp = self.ledger.recompute_dispatch_pipeline_state(pid, now=now)
                if recomp is not None and recomp.status == "completed" and prev_st != "completed":
                    pipelines_completed.append(pid)
                    self._emit(
                        "dispatcher_pipeline_completed",
                        {
                            "pipeline_id": pid,
                            "repo": recomp.repo,
                            "title": recomp.title,
                            "status": recomp.status,
                        },
                    )

        productive = bool(
            spawned or advanced or completed or paused or dead_lettered or recovered or errors or discovered_count
        )
        summary: dict[str, Any] = {
            "ok": True,
            "skipped": False,
            "dry_run": eff_dry,
            "owner_id": owner,
            "discovered": discovered_count,
            "recovered": recovered,
            "spawned": spawned,
            "advanced": advanced,
            "completed": completed,
            "paused": paused,
            "dead_lettered": dead_lettered,
            "pipelines_completed": pipelines_completed,
            "errors": errors,
        }
        if productive and not eff_dry:
            self._emit(
                "dispatcher_tick",
                {
                    "discovered": discovered_count,
                    "recovered": len(recovered),
                    "spawned": len(spawned),
                    "advanced": len(advanced),
                    "completed": len(completed),
                    "paused": len(paused),
                    "dead_lettered": len(dead_lettered),
                    "pipelines_completed": len(pipelines_completed),
                    "errors": len(errors),
                },
            )
        return summary


def summarize_dispatcher_state(
    ledger: FactoryLedger,
    cfg: DispatcherConfig | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    eff_cfg = cfg or load_dispatcher_config()
    items = ledger.list_dispatch_items(limit=1000)
    pipelines = ledger.list_dispatch_pipelines(limit=500)
    by_status: dict[str, int] = {}
    for it in items:
        by_status[it.status] = by_status.get(it.status, 0) + 1
    pipeline_by_status: dict[str, int] = {}
    for pl in pipelines:
        pipeline_by_status[pl.status] = pipeline_by_status.get(pl.status, 0) + 1
    return {
        "enabled": eff_cfg.enabled,
        "paused": eff_cfg.paused,
        "max_concurrent_lanes": eff_cfg.max_concurrent_lanes,
        "require_origin_fresh": eff_cfg.require_origin_fresh,
        "items_total": len(items),
        "items_by_status": by_status,
        "pipelines_total": len(pipelines),
        "pipelines_by_status": pipeline_by_status,
        "dead_letter_count": by_status.get("dead_letter", 0),
        "paused_human_decision_count": by_status.get("paused_human_decision", 0),
        "paused_manual_deploy_count": by_status.get("paused_manual_deploy", 0),
        "checked_at": time.time() if now is None else float(now),
    }


def make_dispatch_item_id(prefix: str = "pipe") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"
