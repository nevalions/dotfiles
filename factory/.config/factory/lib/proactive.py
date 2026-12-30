"""Proactive Factory agent policy, deterministic tick evaluator, and executor (Herdr-native)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Collection, Mapping, Sequence
import uuid

from .beads import (
    BeadIssue,
    EXCLUDED_STATUSES,
    canonical_repo_name,
    choose_authoritative_record,
    get_fresh_bead_snapshot,
    get_fresh_bead_status,
    has_onboarded_beads,
    is_epic_issue,
    is_missing_issue_error,
    list_labeled_ready_beads,
    normalize_issue_title_key,
    parse_iso_timestamp,
    select_semantic_dedupe_candidates,
)
from .capabilities import (
    DEFAULT_MIN_FREE_DISK_GB,
    DEFAULT_MIN_FREE_RAM_GB,
    HostCapabilities,
    HostResources,
    RepoCapability,
    host_resources_from_capabilities,
)
from .fleet import RemoteHostSnapshot, _normalize_closed_map, run_remote_factory_json, split_machine_key
from .ledger import (
    EventRecord,
    FactoryLedger,
    LaneRecord,
    ProactiveProposalRecord,
    ProactiveTriageRecord,
    ReleaseRecord,
    extract_alert_bead_refs,
)

VALID_PROACTIVE_MODES: frozenset[str] = frozenset({"propose", "propose_and_labeled", "auto_spawn"})
VALID_MASTER_SPAWN_POLICIES: frozenset[str] = frozenset({"never", "when_no_workers", "always"})
VALID_TRIAGE_VERDICTS: frozenset[str] = frozenset({"stale", "easy_fix", "manual_decision", "work"})
VALID_UNKNOWN_DESKTOP_HOST_POLICIES: frozenset[str] = frozenset({"allow", "defer"})
ACTIONABLE_BEAD_STATUSES: frozenset[str] = frozenset({"open", "ready"})
TERMINAL_BEAD_STATUSES: frozenset[str] = frozenset(
    {"closed", "tombstone", "done", "cancelled", "canceled", "resolved", "wontfix"}
)
DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS: dict[str, float] = {
    "repo_not_ready": 24.0,
    "desktop_hardware_required": 1.0,
    "bead_not_open": 168.0,
    "blocked_by_dependency": 1.0,
    "ci_prerequisites_missing": 0.25,
    "duplicate_kube_alert": 6.0,
    "manual_or_wrong_repo": 168.0,
    "deferred_until": 24.0,
}
_DEFERRED_UNTIL_RE = re.compile(
    r"\b(?:(?:defer(?:red)?|wait|snooze(?:d)?)\s+until|not\s+before)\s+(\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
_MOVED_TO_REPO_RE = re.compile(
    r"\bmoved\s+to\s+([A-Za-z0-9_][A-Za-z0-9._/-]{1,80})(?=\b|$)",
    re.IGNORECASE,
)
_MOVED_TO_NON_REPO_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "above",
        "an",
        "another",
        "avoid",
        "backlog",
        "be",
        "below",
        "bottom",
        "done",
        "draft",
        "end",
        "fix",
        "handle",
        "have",
        "here",
        "its",
        "keep",
        "later",
        "main",
        "master",
        "new",
        "next",
        "old",
        "our",
        "prod",
        "production",
        "review",
        "run",
        "separate",
        "staging",
        "start",
        "test",
        "the",
        "there",
        "this",
        "top",
        "track",
        "use",
        "verify",
    }
)
_TERMINAL_HANDOFF_NOTES_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "superseded",
        re.compile(r"\bsuperseded\s+by\s+(?:pr|pull\s+request)\s*#?\d+\b", re.IGNORECASE),
    ),
    (
        "already_delivered",
        re.compile(
            r"\balready\s+(?:delivered|shipped|merged|landed)\s+on\s+(?:origin/)?(?:main|master)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "manual_only",
        re.compile(r"\boperator[-_\s]only\s+post[-_\s]merge\b", re.IGNORECASE),
    ),
)
_NON_BLOCKING_DEP_TYPES: frozenset[str] = frozenset(
    {
        "parent-child",
        "parent_child",
        "parent",
        "child",
        "related",
        "relates-to",
        "relates_to",
        "discovered-from",
        "discovered_from",
        "mentions",
        "duplicate-of",
        "duplicate_of",
        "duplicates",
        "supersedes",
        "superseded-by",
        "superseded_by",
    }
)
_BLOCKING_DEP_TYPES: frozenset[str] = frozenset(
    {
        "blocks",
        "blocked_by",
        "blocked-by",
        "depends_on",
        "depends-on",
        "prerequisite",
        "requires",
        "waits_for",
        "waits-for",
    }
)
_MANUAL_OR_WRONG_REPO_LABELS: dict[str, str] = {
    "manual-only": "manual_only",
    "manual_only": "manual_only",
    "human-only": "manual_only",
    "human_only": "manual_only",
    "no-auto-factory": "manual_only",
    "no_auto_factory": "manual_only",
    "physical-hardware": "physical_hardware",
    "physical_hardware": "physical_hardware",
    "hardware-swap": "physical_hardware",
    "hardware_swap": "physical_hardware",
    "windows-only": "external_windows_host",
    "windows_only": "external_windows_host",
    "external-host": "external_windows_host",
    "external_host": "external_windows_host",
    "umbrella": "umbrella_repo",
    "umbrella-repo": "umbrella_repo",
    "umbrella_repo": "umbrella_repo",
    "wrong-repo": "wrong_repo",
    "wrong_repo": "wrong_repo",
}
_MANUAL_OR_WRONG_REPO_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "physical_hardware",
        re.compile(
            r"\b(?:"
            r"physical\s+(?:ssd|nvme|hdd|disk|drive|hardware|ram|memory|nic|cable|psu|power\s+supply|swap|replacement|intervention|access|install)"
            r"|replace\s+(?:the\s+)?physical\s+(?:ssd|nvme|hdd|disk|drive|hardware|ram|memory|nic|psu)"
            r"|(?:ssd|nvme|hdd|drive|disk)\s+(?:swap|replacement)"
            r"|hardware\s+swap"
            r"|bios\s+(?:flash|update|upgrade|setting)"
            r"|uefi\s+(?:flash|update)"
            r"|hands-on\s+hardware"
            r"|on-site\s+(?:hardware|access|swap|replacement|intervention)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "manual_only",
        re.compile(
            r"\b(?:"
            r"manual[-_\s]only"
            r"|human[-_\s]only"
            r"|operator[-_\s]only"
            r"|do\s+not\s+auto[-_\s]?spawn"
            r"|no[-_\s]auto[-_\s]factory"
            r"|manual\s+intervention\s+required"
            r"|requires?\s+(?:manual|human|operator|physical)\s+(?:intervention|action|execution|step|cutover|swap|replacement)"
            r"|cannot\s+be\s+automated"
            r"|not\s+fixable\s+via\s+[A-Za-z0-9._/-]+\s+pr"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "external_windows_host",
        re.compile(
            r"\b(?:"
            r"dual[-_\s]boot"
            r"|windows[-_\s]only"
            r"|windows\s+(?:runner|host|machine|desktop|workstation|vm|pc|installer\s+build|build\s+host|native\s+build|box)"
            r"|(?:on|requires?|needs?|only\s+on)\s+(?:a\s+)?(?:native\s+)?windows(?!-(?:style|like)\b)(?:\s+(?:10|11|host|machine|runner|pc|box))?"
            r"|external\s+(?:windows|macos|darwin)\s+(?:host|runner|machine|box)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "umbrella_repo",
        re.compile(
            r"\b(?:"
            r"gitignored\s+umbrella(?:\s+(?:repo|repository))?"
            r"|umbrella\s+(?:repo|repository)"
            r"|meta[-_\s]repo\s+(?:only|tracking|umbrella)"
            r"|no\s+tracked\s+(?:source|code|files)\s+in\s+this\s+repo"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "wrong_repo",
        re.compile(
            r"\b(?:"
            r"wrong[-_\s]repo(?:sitory)?"
            r"|(?:lives|belongs)\s+in\s+[~A-Za-z0-9._/-]+,\s*not\s+(?:in\s+)?(?:this\s+repo|[~A-Za-z0-9._/-]+)"
            r"|(?:belongs|tracked|managed)\s+in\s+(?:another|a\s+different|external)\s+repo(?:sitory)?"
            r"|not\s+fixable\s+in\s+(?:this\s+repo|[A-Za-z0-9._/-]+)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
)
_NON_ALERTMANAGER_LABELS: frozenset[str] = frozenset({"version-freshness", "cve-lever", "renovate"})
_NON_ALERTMANAGER_NAME_RE = re.compile(
    r"(?:outdated|lineavailable|versioncheckfailing|eolapproaching|endoflife|harbor.*vulnerabilit|criticalvulnerabilities|highvulnerabilitycount)",
    re.IGNORECASE,
)
_KUBE_ALERT_FP_RE = re.compile(
    r"\bkube-alert:([A-Za-z0-9._-]+):([A-Za-z0-9._-]+):([A-Za-z0-9._-]*):([^\s,;)\]`'\"]+)"
)
_KUBE_ALERT_TITLE_RE = re.compile(
    r"\[kube/([A-Za-z0-9._-]+)\]\s+([A-Za-z0-9_.:-]+)\s*\(([^()]+)\)",
    re.IGNORECASE,
)
_GENERIC_ALERT_TARGETS: frozenset[str] = frozenset({"cluster", "all", "*", "unknown", "none", ""})
_IPV4_PORT_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?$")
_IPV6_PORT_RE = re.compile(r"^\[([0-9a-fA-F:]+)\](?::\d+)?$")
_HOST_PORT_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):(\d+)$")
_KUBE_ALERT_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "etcd_storage_latency",
        re.compile(
            r"^etcd(?:walfsync|backendcommit|highcommit|highfsync|highnumberoffailedgrpc|slow|commitduration|fsyncduration|disk)",
            re.IGNORECASE,
        ),
    ),
    (
        "host_disk_smart",
        re.compile(r"^(?:smart|host.*(?:disk|filesystem|inode|readonly|nvme|ioerror))", re.IGNORECASE),
    ),
    (
        "host_kernel_os",
        re.compile(r"^host(?:supersededkernelpackages|rebootrequired)$", re.IGNORECASE),
    ),
    (
        "host_node_health",
        re.compile(
            r"^(?:nodedown|nodenotready|hostoutofmemory|hosthighcpu|hosthighmemory|hostoomkill|nodeclocknotsynchronising|kubenodenotready|kubenodeunreachable)$",
            re.IGNORECASE,
        ),
    ),
    (
        "pvc_storage",
        re.compile(r"(?:pvcusagehigh|persistentvolumefillingup|kubeletvolume)", re.IGNORECASE),
    ),
)
_DESKTOP_HARDWARE_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pipewire", re.compile(r"\bpipewire\b", re.IGNORECASE)),
    ("pulseaudio", re.compile(r"\bpulseaudio\b", re.IGNORECASE)),
    ("wireplumber", re.compile(r"\bwireplumber\b", re.IGNORECASE)),
    ("wayland", re.compile(r"\bwayland\b", re.IGNORECASE)),
    ("hyprland", re.compile(r"\bhyprland\b", re.IGNORECASE)),
    ("sway", re.compile(r"\bsway(?:wm|msg|lock|idle)\b", re.IGNORECASE)),
    ("waybar", re.compile(r"\bwaybar\b", re.IGNORECASE)),
    ("x11", re.compile(r"\bx11\b|\bxorg\b|\bxwayland\b", re.IGNORECASE)),
    ("bluetooth", re.compile(r"\bbluetooth\b|\bbluez\b", re.IGNORECASE)),
    ("webcam", re.compile(r"\bwebcam\b|\bv4l2\b", re.IGNORECASE)),
    ("microphone", re.compile(r"\bmicrophone\b", re.IGNORECASE)),
    (
        "audio_device",
        re.compile(r"\baudio[\s_-]+(?:device|input|output|sink|source|capture|playback)\b|\balsa\b", re.IGNORECASE),
    ),
    ("gpu", re.compile(r"\bgpu\b|\bvulkan\b|\bvaapi\b|\bopengl\b", re.IGNORECASE)),
    ("nvidia", re.compile(r"\bnvidia\b|\bcuda\b", re.IGNORECASE)),
    ("gui", re.compile(r"\bgui\b", re.IGNORECASE)),
)
_DESKTOP_HARDWARE_LABELS: dict[str, str] = {
    "desktop": "desktop",
    "desktop-only": "desktop",
    "requires-desktop": "desktop",
    "hardware": "hardware",
    "requires-hardware": "hardware",
    "gui": "gui",
    "wayland": "wayland",
    "hyprland": "hyprland",
    "x11": "x11",
    "pipewire": "pipewire",
    "pulseaudio": "pulseaudio",
    "audio": "audio_device",
    "requires-audio": "audio_device",
    "bluetooth": "bluetooth",
    "webcam": "webcam",
    "microphone": "microphone",
    "gpu": "gpu",
    "requires-gpu": "gpu",
    "nvidia": "nvidia",
}
DEFAULT_TRIAGE_SNOOZE_HOURS: dict[str, float] = {
    "stale": 168.0,
    "easy_fix": 24.0,
    "manual_decision": 168.0,
    "work": 24.0,
}
DEFAULT_AUTO_SPAWN_LABEL = "auto-factory"
DEFAULT_POLL_INTERVAL_S = 300.0
DEFAULT_BEADS_SYNC_INTERVAL_S = 900.0
DEFAULT_COOLDOWN_S = 3600.0
DEFAULT_PROPOSAL_ESCALATION_S = 900.0
DEFAULT_PROPOSAL_ALERT_TTL_S = 86400.0
TERMINAL_LANE_STATUSES: frozenset[str] = frozenset({"DONE", "CLEANED", "CANCELLED"})
_PROTECTED_ALERT_SOURCES: frozenset[str] = frozenset(
    {
        "wiki_queue_failed",
        "wiki_delta_invalid",
        "wiki_hub_lint",
        "honcho_not_configured",
        "honcho_closeout_failed",
    }
)
_PROACTIVE_PENDING_ALERT_SOURCES: frozenset[str] = frozenset(
    {
        "proactive_timeout",
        "proactive_fallback",
        "proactive_undelivered",
    }
)


@dataclass(frozen=True)
class ProactiveConfig:
    """Standing policy for the Herdr-orchestrated Proactive Factory agent."""

    enabled: bool = False
    paused: bool = False
    mode: str = "propose_and_labeled"
    auto_spawn_label: str = DEFAULT_AUTO_SPAWN_LABEL
    allow_repos: tuple[str, ...] = ()
    disabled_repos: tuple[str, ...] = ()
    repo_priority: tuple[str, ...] = ()
    max_auto_lanes: int = 2
    max_proposals_per_tick: int = 3
    max_release_alerts_per_tick: int = 3
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    beads_sync_interval_s: float = DEFAULT_BEADS_SYNC_INTERVAL_S
    cooldown_seconds: float = DEFAULT_COOLDOWN_S
    preferred_worker: str = ""
    quiet_hours: tuple[int, int] | None = None
    model: str = "gemini-helium-high"
    master_spawn_policy: str = "when_no_workers"
    master_max_auto_lanes: int = 1
    master_max_work_lanes: int | None = None
    worker_max_auto_lanes: int | None = None
    worker_max_work_lanes: int | None = None
    worker_auto_lanes: dict[str, int] = field(default_factory=dict)
    worker_work_lanes: dict[str, int] = field(default_factory=dict)
    master_allow_repos: tuple[str, ...] = ()
    min_free_ram_gb: float = DEFAULT_MIN_FREE_RAM_GB
    min_free_disk_gb: float = DEFAULT_MIN_FREE_DISK_GB
    proposal_escalation_seconds: float = DEFAULT_PROPOSAL_ESCALATION_S
    auto_spawn_work: bool = False
    auto_spawn_work_max_priority: int = 2
    max_held_lanes: int | None = None
    flash_fast_path: bool = True
    preflight_admission: bool = True
    host_desktop_capabilities: dict[str, bool] = field(default_factory=dict)
    unknown_desktop_host_policy: str = "allow"
    heavy_build_routing: bool = True
    build_node_rules: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "paused": self.paused,
            "mode": self.mode,
            "auto_spawn_label": self.auto_spawn_label,
            "allow_repos": list(self.allow_repos),
            "disabled_repos": list(self.disabled_repos),
            "repo_priority": list(self.repo_priority),
            "max_auto_lanes": self.max_auto_lanes,
            "max_proposals_per_tick": self.max_proposals_per_tick,
            "max_release_alerts_per_tick": self.max_release_alerts_per_tick,
            "poll_interval_s": self.poll_interval_s,
            "beads_sync_interval_s": self.beads_sync_interval_s,
            "cooldown_seconds": self.cooldown_seconds,
            "preferred_worker": self.preferred_worker,
            "quiet_hours": list(self.quiet_hours) if self.quiet_hours is not None else None,
            "model": self.model,
            "master_spawn_policy": self.master_spawn_policy,
            "master_max_auto_lanes": self.master_max_auto_lanes,
            "master_max_work_lanes": self.master_max_work_lanes,
            "worker_max_auto_lanes": self.worker_max_auto_lanes,
            "worker_max_work_lanes": self.worker_max_work_lanes,
            "worker_auto_lanes": dict(sorted(self.worker_auto_lanes.items())),
            "worker_work_lanes": dict(sorted(self.worker_work_lanes.items())),
            "master_allow_repos": list(self.master_allow_repos),
            "min_free_ram_gb": self.min_free_ram_gb,
            "min_free_disk_gb": self.min_free_disk_gb,
            "proposal_escalation_seconds": self.proposal_escalation_seconds,
            "auto_spawn_work": self.auto_spawn_work,
            "auto_spawn_work_max_priority": self.auto_spawn_work_max_priority,
            "max_held_lanes": self.max_held_lanes,
            "flash_fast_path": self.flash_fast_path,
            "preflight_admission": self.preflight_admission,
            "host_desktop_capabilities": dict(sorted(self.host_desktop_capabilities.items())),
            "unknown_desktop_host_policy": self.unknown_desktop_host_policy,
            "heavy_build_routing": self.heavy_build_routing,
            "build_node_rules": [dict(rule) for rule in self.build_node_rules],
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
    issue_type: str = "task"
    description: str = ""
    notes: str = ""
    blocked_by: tuple[str, ...] = ()
    dependency_count: int = 0

    def dedupe_key(self) -> str:
        canon_repo = canonical_repo_name(self.repo, self.repo_path, self.machine)
        return f"{canon_repo}:{self.issue_id}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AdmissionCheckResult:
    """Deterministic pre-spawn admission preflight result for a single candidate."""

    admitted: bool
    category: str = ""
    reasons: tuple[str, ...] = ()
    detail: str = ""
    triage_verdict: str = ""
    snooze_seconds: float = 0.0
    fresh_status: str = ""
    hardware_requirements: tuple[str, ...] = ()
    target_machine: str = ""
    repo_path: str = ""
    blocking_dependencies: tuple[str, ...] = ()
    duplicate_of: str = ""
    manual_markers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canonical_dedupe_key(raw_key: str, *, repo: str = "", issue_id: str = "") -> str:
    """Normalize current or legacy (`machine:machine/repo:id`) cooldown keys to `canonical_repo:issue_id`."""
    cleaned = (raw_key or "").strip()
    if cleaned:
        parts = cleaned.split(":")
        if len(parts) >= 3:
            machine_part = parts[0]
            repo_part = parts[1]
            id_part = parts[-1]
            return f"{canonical_repo_name(repo_part, '', machine_part)}:{id_part}"
        if len(parts) == 2:
            repo_part, id_part = parts
            return f"{canonical_repo_name(repo_part)}:{id_part}"
        return cleaned
    if repo and issue_id:
        return f"{canonical_repo_name(repo)}:{issue_id}"
    return ""


def _candidate_superseded_by_closed(cand: ProactiveCandidate, closed_ts_str: str | None) -> bool:
    if closed_ts_str is None:
        return False
    cand_ts = parse_iso_timestamp(cand.updated_at)
    if cand_ts is None:
        cand_ts = parse_iso_timestamp(cand.created_at)
    closed_ts = parse_iso_timestamp(closed_ts_str)
    if cand_ts is None or closed_ts is None:
        return True
    return closed_ts >= cand_ts


def dedupe_proactive_candidates(
    candidates: Sequence[ProactiveCandidate],
    *,
    closed_issues: Mapping[str, str] | None = None,
    preferred_worker: str = "",
    prefer_remote: bool = False,
) -> list[ProactiveCandidate]:
    """Deduplicate proactive candidates by `(canonical_repo, issue_id)` before status/epic filtering."""
    norm_closed = _normalize_closed_map(closed_issues)
    winners: dict[tuple[str, str], ProactiveCandidate] = {}
    all_labels: dict[tuple[str, str], list[str]] = {}

    for cand in candidates:
        canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
        key = (canon_repo, cand.issue_id)
        bucket = all_labels.setdefault(key, [])
        for lbl in cand.labels:
            if lbl and lbl not in bucket:
                bucket.append(lbl)
        existing = winners.get(key)
        if existing is None:
            winners[key] = cand
        else:
            winners[key] = choose_authoritative_record(
                existing,
                cand,
                preferred_machine=preferred_worker,
                prefer_epic=True,
                prefer_remote=prefer_remote,
            )

    out: list[ProactiveCandidate] = []
    for key, winner in winners.items():
        status_l = winner.status.strip().lower()
        if status_l in EXCLUDED_STATUSES:
            continue
        canon_key = f"{key[0]}:{key[1]}"
        if _candidate_superseded_by_closed(winner, norm_closed.get(canon_key)):
            continue
        merged_labels = tuple(all_labels.get(key) or ())
        if merged_labels and set(merged_labels) != set(winner.labels):
            winner = replace(winner, labels=merged_labels)
        out.append(winner)
    return out


@dataclass(frozen=True)
class ProactiveTickPlan:
    """Pure, deterministic output of `evaluate_proactive_tick`."""

    skipped: bool = False
    skip_reason: str = ""
    active_lanes: int = 0
    held_lanes: int = 0
    available_slots: int = 0
    spawn_actions: tuple[ProactiveCandidate, ...] = ()
    proposals: tuple[ProactiveCandidate, ...] = ()
    release_alerts: tuple[dict[str, Any], ...] = ()
    execution_mode: str = "standalone"
    online_workers: tuple[str, ...] = ()
    host_capable: bool | None = None
    host_block_reasons: tuple[str, ...] = ()
    skipped_incapable: tuple[dict[str, Any], ...] = ()
    admission_deferred: tuple[dict[str, Any], ...] = ()
    freshness_warnings: tuple[dict[str, Any], ...] = ()
    routing_decisions: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "active_lanes": self.active_lanes,
            "held_lanes": self.held_lanes,
            "available_slots": self.available_slots,
            "execution_mode": self.execution_mode,
            "online_workers": list(self.online_workers),
            "host_capable": self.host_capable,
            "host_block_reasons": list(self.host_block_reasons),
            "skipped_incapable": list(self.skipped_incapable),
            "admission_deferred": list(self.admission_deferred),
            "freshness_warnings": list(self.freshness_warnings),
            "routing_decisions": list(self.routing_decisions),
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


def _norm_worker_lane_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        name = str(k or "").strip()
        if not name or v is None or v == "" or isinstance(v, bool):
            continue
        try:
            out[name] = max(0, int(v))
        except (TypeError, ValueError):
            continue
    return dict(sorted(out.items()))


def _norm_host_bool_map(raw: Any) -> dict[str, bool]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, bool] = {}
    for k, v in raw.items():
        name = str(k or "").strip()
        if not name:
            continue
        if isinstance(v, bool):
            out[name] = v
        elif isinstance(v, str):
            low = v.strip().lower()
            if low in ("1", "true", "yes", "on", "desktop"):
                out[name] = True
            elif low in ("0", "false", "no", "off", "headless"):
                out[name] = False
        elif isinstance(v, (int, float)):
            out[name] = bool(v)
    return dict(sorted(out.items()))


def _parse_optional_nonneg_int(raw: Any) -> int | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def effective_master_work_lanes(cfg: ProactiveConfig) -> int:
    """Return effective max concurrent active lanes fillable by `work` auto-spawn on Master HQ."""
    if cfg.master_max_work_lanes is None:
        return cfg.master_max_auto_lanes
    return min(max(0, int(cfg.master_max_work_lanes)), cfg.master_max_auto_lanes)


def effective_worker_auto_lanes(cfg: ProactiveConfig, machine: str) -> int | None:
    """Return effective max concurrent auto-spawn lanes for `machine` (per-worker override or global default)."""
    mach = (machine or "").strip()
    if mach and mach in cfg.worker_auto_lanes:
        return max(0, int(cfg.worker_auto_lanes[mach]))
    return cfg.worker_max_auto_lanes


def effective_worker_work_lanes(cfg: ProactiveConfig, machine: str) -> int | None:
    """Return effective max concurrent `work` auto-spawn lanes for `machine`, capped by its auto-lanes limit."""
    mach = (machine or "").strip()
    auto_cap = effective_worker_auto_lanes(cfg, mach)
    if mach and mach in cfg.worker_work_lanes:
        work_cap: int | None = max(0, int(cfg.worker_work_lanes[mach]))
    else:
        work_cap = cfg.worker_max_work_lanes
    if work_cap is None:
        return auto_cap
    if auto_cap is None:
        return work_cap
    return min(work_cap, auto_cap)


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
    disabled_repos = _norm_repos(data.get("disabled_repos"))
    repo_priority = _norm_repos(data.get("repo_priority"))
    try:
        max_auto_lanes = max(0, int(data.get("max_auto_lanes", 2)))
    except (TypeError, ValueError):
        max_auto_lanes = 2
    try:
        max_proposals = max(0, int(data.get("max_proposals_per_tick", 3)))
    except (TypeError, ValueError):
        max_proposals = 3
    try:
        max_release_alerts = max(0, int(data.get("max_release_alerts_per_tick", 3)))
    except (TypeError, ValueError):
        max_release_alerts = 3
    try:
        poll_interval_s = max(30.0, float(data.get("poll_interval_s", DEFAULT_POLL_INTERVAL_S)))
    except (TypeError, ValueError):
        poll_interval_s = DEFAULT_POLL_INTERVAL_S
    raw_beads_sync = active_env.get("FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S", "").strip()
    try:
        beads_sync_interval_s = max(
            0.0,
            float(
                raw_beads_sync
                if raw_beads_sync
                else data.get("beads_sync_interval_s", DEFAULT_BEADS_SYNC_INTERVAL_S)
            ),
        )
    except (TypeError, ValueError):
        beads_sync_interval_s = DEFAULT_BEADS_SYNC_INTERVAL_S
    try:
        cooldown_s = max(60.0, float(data.get("cooldown_seconds", DEFAULT_COOLDOWN_S)))
    except (TypeError, ValueError):
        cooldown_s = DEFAULT_COOLDOWN_S

    preferred_worker = str(data.get("preferred_worker") or "").strip()
    quiet_hours = _parse_quiet_hours(data.get("quiet_hours"))
    model = str(data.get("model") or "gemini-helium-high").strip() or "gemini-helium-high"

    raw_master_policy = (
        active_env.get("FACTORY_PROACTIVE_MASTER_SPAWN", "").strip().lower()
        or str(data.get("master_spawn_policy") or "when_no_workers").strip().lower()
    )
    master_spawn_policy = raw_master_policy if raw_master_policy in VALID_MASTER_SPAWN_POLICIES else "when_no_workers"
    try:
        master_max_auto_lanes = max(0, int(data.get("master_max_auto_lanes", 1)))
    except (TypeError, ValueError):
        master_max_auto_lanes = 1
    master_max_work_lanes = _parse_optional_nonneg_int(data.get("master_max_work_lanes"))
    worker_max_auto_lanes = _parse_optional_nonneg_int(data.get("worker_max_auto_lanes"))
    worker_max_work_lanes = _parse_optional_nonneg_int(data.get("worker_max_work_lanes"))
    worker_auto_lanes = _norm_worker_lane_map(data.get("worker_auto_lanes"))
    worker_work_lanes = _norm_worker_lane_map(data.get("worker_work_lanes"))
    master_allow_repos = _norm_repos(data.get("master_allow_repos"))
    try:
        min_free_ram_gb = max(0.0, float(data.get("min_free_ram_gb", DEFAULT_MIN_FREE_RAM_GB)))
    except (TypeError, ValueError):
        min_free_ram_gb = DEFAULT_MIN_FREE_RAM_GB
    try:
        min_free_disk_gb = max(0.0, float(data.get("min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB)))
    except (TypeError, ValueError):
        min_free_disk_gb = DEFAULT_MIN_FREE_DISK_GB
    raw_esc = active_env.get("FACTORY_PROACTIVE_ESCALATE_SECONDS", "").strip()
    try:
        proposal_escalation_s = max(
            0.0,
            float(raw_esc if raw_esc else data.get("proposal_escalation_seconds", DEFAULT_PROPOSAL_ESCALATION_S)),
        )
    except (TypeError, ValueError):
        proposal_escalation_s = DEFAULT_PROPOSAL_ESCALATION_S
    auto_spawn_work = bool(data.get("auto_spawn_work", False))
    env_work = active_env.get("FACTORY_PROACTIVE_AUTO_SPAWN_WORK", "").strip().lower()
    if env_work in ("1", "true", "yes", "on"):
        auto_spawn_work = True
    elif env_work in ("0", "false", "no", "off"):
        auto_spawn_work = False
    try:
        auto_spawn_work_max_priority = max(0, min(4, int(data.get("auto_spawn_work_max_priority", 2))))
    except (TypeError, ValueError):
        auto_spawn_work_max_priority = 2
    max_held_lanes: int | None = None
    raw_env_held = active_env.get("FACTORY_PROACTIVE_MAX_HELD_LANES", "").strip()
    raw_held = raw_env_held if raw_env_held != "" else data.get("max_held_lanes")
    if raw_held is not None and str(raw_held).strip() != "":
        try:
            max_held_lanes = max(0, int(raw_held))
        except (TypeError, ValueError):
            max_held_lanes = None
    flash_fast_path = bool(data.get("flash_fast_path", True))
    env_flash = active_env.get("FACTORY_PROACTIVE_FLASH_FAST_PATH", "").strip().lower()
    if env_flash in ("1", "true", "yes", "on"):
        flash_fast_path = True
    elif env_flash in ("0", "false", "no", "off"):
        flash_fast_path = False
    preflight_admission = bool(data.get("preflight_admission", True))
    env_preflight = active_env.get("FACTORY_PROACTIVE_PREFLIGHT_ADMISSION", "").strip().lower()
    if env_preflight in ("1", "true", "yes", "on"):
        preflight_admission = True
    elif env_preflight in ("0", "false", "no", "off"):
        preflight_admission = False
    host_desktop_capabilities = _norm_host_bool_map(data.get("host_desktop_capabilities"))
    raw_unknown_desktop = (
        active_env.get("FACTORY_PROACTIVE_UNKNOWN_DESKTOP_POLICY", "").strip().lower()
        or str(data.get("unknown_desktop_host_policy") or "allow").strip().lower()
    )
    unknown_desktop_host_policy = (
        raw_unknown_desktop if raw_unknown_desktop in VALID_UNKNOWN_DESKTOP_HOST_POLICIES else "allow"
    )
    heavy_build_routing = bool(data.get("heavy_build_routing", True))
    env_heavy = active_env.get("FACTORY_PROACTIVE_HEAVY_BUILD_ROUTING", "").strip().lower()
    if env_heavy in ("1", "true", "yes", "on"):
        heavy_build_routing = True
    elif env_heavy in ("0", "false", "no", "off"):
        heavy_build_routing = False
    build_node_rules = _norm_build_node_rules(data.get("build_node_rules"))

    return ProactiveConfig(
        enabled=enabled,
        paused=paused,
        mode=mode,
        auto_spawn_label=label,
        allow_repos=allow_repos,
        disabled_repos=disabled_repos,
        repo_priority=repo_priority,
        max_auto_lanes=max_auto_lanes,
        max_proposals_per_tick=max_proposals,
        max_release_alerts_per_tick=max_release_alerts,
        poll_interval_s=poll_interval_s,
        beads_sync_interval_s=beads_sync_interval_s,
        cooldown_seconds=cooldown_s,
        preferred_worker=preferred_worker,
        quiet_hours=quiet_hours,
        model=model,
        master_spawn_policy=master_spawn_policy,
        master_max_auto_lanes=master_max_auto_lanes,
        master_max_work_lanes=master_max_work_lanes,
        worker_max_auto_lanes=worker_max_auto_lanes,
        worker_max_work_lanes=worker_max_work_lanes,
        worker_auto_lanes=worker_auto_lanes,
        worker_work_lanes=worker_work_lanes,
        master_allow_repos=master_allow_repos,
        min_free_ram_gb=min_free_ram_gb,
        min_free_disk_gb=min_free_disk_gb,
        proposal_escalation_seconds=proposal_escalation_s,
        auto_spawn_work=auto_spawn_work,
        auto_spawn_work_max_priority=auto_spawn_work_max_priority,
        max_held_lanes=max_held_lanes,
        flash_fast_path=flash_fast_path,
        preflight_admission=preflight_admission,
        host_desktop_capabilities=host_desktop_capabilities,
        unknown_desktop_host_policy=unknown_desktop_host_policy,
        heavy_build_routing=heavy_build_routing,
        build_node_rules=build_node_rules,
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


def canonical_repo_entry(entry: str) -> str:
    """Normalize a repo name, `machine/repo`, `machine:/path`, or `/abs/path` to its canonical repo name."""
    raw = str(entry or "").strip()
    if not raw:
        return ""
    if raw.startswith("/") or raw.startswith("~"):
        return Path(raw).expanduser().name or raw
    if ":" in raw:
        _, _, remainder = raw.partition(":")
        if remainder.startswith("/") or remainder.startswith("~"):
            return Path(remainder).expanduser().name or remainder
    if "/" in raw:
        return raw.split("/", 1)[1].strip() or raw
    return raw


def _repo_candidates(
    repo: str,
    *,
    repo_path: str = "",
    machine: str = "",
    repo_slug: str = "",
) -> set[str]:
    canon = canonical_repo_name(repo, repo_path, machine)
    base_repo = (repo or "").split("/", 1)[-1].strip() if repo else ""
    _, raw_path = split_machine_key(repo_path or "")
    return {
        v
        for v in (
            (repo or "").strip(),
            canon,
            base_repo,
            (repo_slug or "").strip(),
            (repo_path or "").strip(),
            raw_path.strip(),
        )
        if v
    }


def _repo_matches_entries(
    repo: str,
    entries: Sequence[str],
    *,
    repo_path: str = "",
    machine: str = "",
    repo_slug: str = "",
) -> bool:
    if not entries:
        return False
    candidates = _repo_candidates(repo, repo_path=repo_path, machine=machine, repo_slug=repo_slug)
    if not candidates:
        return False
    for raw_entry in entries:
        entry = str(raw_entry or "").strip()
        if not entry:
            continue
        if entry in candidates:
            return True
        norm_entry = canonical_repo_entry(entry)
        if norm_entry and norm_entry in candidates:
            return True
    return False


def is_repo_disabled(
    repo: str,
    disabled_repos: Sequence[str],
    *,
    repo_path: str = "",
    machine: str = "",
    repo_slug: str = "",
) -> bool:
    """Return True if `repo` is explicitly toggled off in `disabled_repos`."""
    return _repo_matches_entries(
        repo,
        disabled_repos,
        repo_path=repo_path,
        machine=machine,
        repo_slug=repo_slug,
    )


def is_repo_autospawn_enabled(
    cfg: ProactiveConfig,
    repo: str,
    *,
    repo_path: str = "",
    machine: str = "",
    repo_slug: str = "",
    for_master_local: bool = False,
) -> bool:
    """Return True if `repo` is allowed to autospawn under `cfg`."""
    if is_repo_disabled(
        repo,
        cfg.disabled_repos,
        repo_path=repo_path,
        machine=machine,
        repo_slug=repo_slug,
    ):
        return False
    allow = (cfg.master_allow_repos or cfg.allow_repos) if for_master_local else cfg.allow_repos
    if cfg.mode == "auto_spawn":
        return _repo_matches_entries(
            repo,
            allow,
            repo_path=repo_path,
            machine=machine,
            repo_slug=repo_slug,
        )
    if allow:
        return _repo_matches_entries(
            repo,
            allow,
            repo_path=repo_path,
            machine=machine,
            repo_slug=repo_slug,
        )
    return True


def repo_priority_rank(
    repo: str,
    repo_priority: Sequence[str],
    *,
    repo_path: str = "",
    machine: str = "",
    repo_slug: str = "",
) -> int | None:
    """Return 0-based priority index if `repo` is listed in `repo_priority`, else None."""
    if not repo_priority:
        return None
    candidates = _repo_candidates(repo, repo_path=repo_path, machine=machine, repo_slug=repo_slug)
    if not candidates:
        return None
    for idx, raw_entry in enumerate(repo_priority):
        entry = str(raw_entry or "").strip()
        if not entry:
            continue
        if entry in candidates:
            return idx
        norm_entry = canonical_repo_entry(entry)
        if norm_entry and norm_entry in candidates:
            return idx
    return None


def candidate_sort_key(cand: ProactiveCandidate, cfg: ProactiveConfig) -> tuple[int, int, int, int, int, str]:
    """Order candidates: enabled first, P0 criticals first (by repo rank), then repo priority order, then P1-P4."""
    disabled = 1 if is_repo_disabled(cand.repo, cfg.disabled_repos, repo_path=cand.repo_path, machine=cand.machine) else 0
    rank = repo_priority_rank(cand.repo, cfg.repo_priority, repo_path=cand.repo_path, machine=cand.machine)
    is_p0 = 0 if cand.priority == 0 else 1
    if rank is not None:
        return (disabled, is_p0, 0, rank, cand.priority, cand.issue_id)
    return (disabled, is_p0, 1, 0, cand.priority, cand.issue_id)


def update_proactive_repo_policy(
    cfg: ProactiveConfig,
    *,
    enable: Sequence[str] = (),
    disable: Sequence[str] = (),
    toggle: Sequence[str] = (),
    set_priority: Sequence[str] | None = None,
    move_repo: str | None = None,
    move_direction: str | None = None,
    move_rank: int | None = None,
    clear_priority: Sequence[str] = (),
    reset_priority: bool = False,
) -> ProactiveConfig:
    """Return an updated `ProactiveConfig` after applying repo toggle and priority mutations."""
    allow_list = list(cfg.allow_repos)
    disabled_list = list(cfg.disabled_repos)
    priority_list: list[str] = []
    for raw in cfg.repo_priority:
        canon = canonical_repo_entry(raw)
        if canon and canon not in priority_list:
            priority_list.append(canon)

    def _remove_matching(items: list[str], target_canon: str) -> list[str]:
        return [item for item in items if canonical_repo_entry(item) != target_canon and item != target_canon]

    def _enable_one(raw_repo: str) -> None:
        nonlocal disabled_list, allow_list
        canon = canonical_repo_entry(raw_repo)
        if not canon:
            return
        disabled_list = _remove_matching(disabled_list, canon)
        if (allow_list or cfg.mode == "auto_spawn") and not _repo_matches_entries(canon, allow_list):
            allow_list.append(canon)

    def _disable_one(raw_repo: str) -> None:
        nonlocal disabled_list
        canon = canonical_repo_entry(raw_repo)
        if not canon:
            return
        if not _repo_matches_entries(canon, disabled_list):
            disabled_list.append(canon)

    for raw in enable:
        _enable_one(raw)
    for raw in disable:
        _disable_one(raw)
    for raw in toggle:
        canon = canonical_repo_entry(raw)
        if not canon:
            continue
        cur_cfg = replace(cfg, allow_repos=tuple(allow_list), disabled_repos=tuple(disabled_list))
        if is_repo_autospawn_enabled(cur_cfg, canon):
            _disable_one(canon)
        else:
            _enable_one(canon)

    if reset_priority:
        priority_list = []
    elif set_priority is not None:
        next_prio: list[str] = []
        for raw in set_priority:
            canon = canonical_repo_entry(raw)
            if canon and canon not in next_prio:
                next_prio.append(canon)
        priority_list = next_prio

    for raw in clear_priority:
        canon = canonical_repo_entry(raw)
        if canon:
            priority_list = [r for r in priority_list if r != canon]

    if move_repo:
        canon = canonical_repo_entry(move_repo)
        if canon:
            direction = (move_direction or "").strip().lower()
            if move_rank is not None:
                priority_list = [r for r in priority_list if r != canon]
                idx = max(0, min(len(priority_list), int(move_rank) - 1))
                priority_list.insert(idx, canon)
            elif direction == "top":
                priority_list = [r for r in priority_list if r != canon]
                priority_list.insert(0, canon)
            elif direction == "bottom":
                priority_list = [r for r in priority_list if r != canon]
                priority_list.append(canon)
            elif direction == "clear":
                priority_list = [r for r in priority_list if r != canon]
            elif direction == "up":
                if canon in priority_list:
                    idx = priority_list.index(canon)
                    if idx > 0:
                        priority_list[idx - 1], priority_list[idx] = priority_list[idx], priority_list[idx - 1]
                else:
                    priority_list.append(canon)
            elif direction == "down":
                if canon in priority_list:
                    idx = priority_list.index(canon)
                    if idx + 1 < len(priority_list):
                        priority_list[idx], priority_list[idx + 1] = priority_list[idx + 1], priority_list[idx]
                    else:
                        priority_list.pop(idx)

    return replace(
        cfg,
        allow_repos=tuple(allow_list),
        disabled_repos=tuple(disabled_list),
        repo_priority=tuple(priority_list),
    )


def build_autospawn_repos(
    cfg: ProactiveConfig,
    *,
    beads_snapshot: Mapping[str, Any] | None = None,
    lanes: Sequence[LaneRecord] = (),
    releases: Sequence[ReleaseRecord] = (),
    extra_repos: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Build unified per-repo autospawn status and priority inventory for HQ and CLI."""
    buckets: dict[str, dict[str, Any]] = {}

    def _ensure(canon: str) -> dict[str, Any] | None:
        name = canonical_repo_entry(canon)
        if not name:
            return None
        row = buckets.get(name)
        if row is None:
            row = {
                "repo": name,
                "open_beads": 0,
                "p0_beads": 0,
                "in_progress_beads": 0,
                "blocked_beads": 0,
                "active_lanes": 0,
                "held_lanes": 0,
                "machines": [],
                "repo_paths": [],
            }
            buckets[name] = row
        return row

    def _record_loc(row: dict[str, Any], *, machine: str = "", repo_path: str = "") -> None:
        mach_label = (machine or "").strip() or "local"
        if mach_label not in row["machines"]:
            row["machines"].append(mach_label)
        clean_path = (repo_path or "").strip()
        if clean_path and clean_path not in row["repo_paths"]:
            row["repo_paths"].append(clean_path)

    bs = beads_snapshot or {}
    for raw_rpath in bs.get("repo_paths") or ():
        rpath_s = str(raw_rpath or "").strip()
        if not rpath_s:
            continue
        mach, raw_p = split_machine_key(rpath_s)
        canon = canonical_repo_name("", rpath_s, mach)
        row = _ensure(canon)
        if row is not None:
            _record_loc(row, machine=mach, repo_path=rpath_s if mach else raw_p)

    for issue in bs.get("issues") or ():
        if isinstance(issue, BeadIssue):
            i_repo, i_path, i_mach, i_status, i_prio = issue.repo, issue.repo_path, issue.machine, issue.status, issue.priority
        elif isinstance(issue, Mapping):
            i_repo = str(issue.get("repo") or "")
            i_path = str(issue.get("repo_path") or "")
            i_mach = str(issue.get("machine") or "")
            i_status = str(issue.get("status") or "")
            i_prio = int(issue.get("priority") if issue.get("priority") is not None else 2)
        else:
            continue
        if not i_mach and ":" in i_path and not i_path.startswith("/"):
            i_mach, _ = split_machine_key(i_path)
        canon = canonical_repo_name(i_repo, i_path, i_mach)
        row = _ensure(canon)
        if row is None:
            continue
        _record_loc(row, machine=i_mach, repo_path=i_path)
        st = (i_status or "").strip().lower()
        if st in ("open", "ready"):
            row["open_beads"] += 1
            if i_prio == 0:
                row["p0_beads"] += 1
        elif st == "in_progress":
            row["in_progress_beads"] += 1
        elif st == "blocked":
            row["blocked_beads"] += 1

    for ln in lanes:
        canon = canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine)
        row = _ensure(canon)
        if row is None:
            continue
        _record_loc(row, machine=ln.machine, repo_path=ln.repo_root)
        if ln.status == "HELD":
            row["held_lanes"] += 1
        elif ln.status not in TERMINAL_LANE_STATUSES:
            row["active_lanes"] += 1

    for rel in releases:
        canon = canonical_repo_name(rel.repo_name, rel.repo_root, rel.machine)
        row = _ensure(canon)
        if row is None:
            continue
        _record_loc(row, machine=rel.machine, repo_path=rel.repo_root)

    for raw in (*cfg.allow_repos, *cfg.master_allow_repos, *cfg.disabled_repos, *cfg.repo_priority, *extra_repos):
        _ensure(str(raw or ""))

    rows: list[dict[str, Any]] = []
    for name, row in buckets.items():
        disabled = is_repo_disabled(name, cfg.disabled_repos)
        enabled = is_repo_autospawn_enabled(cfg, name, for_master_local=False)
        master_enabled = is_repo_autospawn_enabled(cfg, name, for_master_local=True)
        rank0 = repo_priority_rank(name, cfg.repo_priority)
        priority_rank = (rank0 + 1) if rank0 is not None else None
        row["enabled"] = enabled
        row["master_enabled"] = master_enabled
        row["disabled"] = disabled
        row["priority_rank"] = priority_rank
        row["machines"] = sorted(row["machines"], key=lambda m: (0 if m == "local" else 1, m))
        row["repo_paths"] = sorted(row["repo_paths"])
        rows.append(row)

    rows.sort(
        key=lambda r: (
            0 if r["enabled"] else 1,
            0 if r["priority_rank"] is not None else 1,
            r["priority_rank"] if r["priority_rank"] is not None else 0,
            r["repo"].lower(),
        )
    )
    return rows


def auto_spawn_empty_allowlist_warning(cfg: ProactiveConfig) -> str | None:
    """Return an actionable warning when auto_spawn has an empty fail-closed allow_repos list."""
    if cfg.mode != "auto_spawn" or cfg.allow_repos:
        return None
    master_count = len(cfg.master_allow_repos)
    if master_count > 0:
        return (
            "mode=auto_spawn treats allow_repos as a strict fail-closed allowlist; "
            f"allow_repos is empty so all worker repos are disabled while master_allow_repos "
            f"({master_count} repo(s)) still allows Master HQ local fallback. "
            "Enable repos via `factory-ctl proactive repos enable <repo>` (or `--allow-repo <repo>`), "
            "or switch back to `propose_and_labeled`."
        )
    return (
        "mode=auto_spawn treats allow_repos as a strict fail-closed allowlist; "
        "allow_repos and master_allow_repos are both empty so all worker and Master HQ repos are disabled. "
        "Enable repos via `factory-ctl proactive repos enable <repo>` (or `--allow-repo <repo>`), "
        "or switch back to `propose_and_labeled`."
    )


def _repo_matches_allowlist(candidate: ProactiveCandidate, allow_repos: tuple[str, ...]) -> bool:
    return _repo_matches_entries(
        candidate.repo,
        allow_repos,
        repo_path=candidate.repo_path,
        machine=candidate.machine,
    )


def _triage_is_current(rec: ProactiveTriageRecord, cand: ProactiveCandidate) -> bool:
    if not rec.bead_updated_at or not cand.updated_at:
        return True
    return rec.bead_updated_at == cand.updated_at


def _extract_capability_verdict(raw: Any) -> tuple[bool, tuple[str, ...]]:
    if isinstance(raw, RepoCapability):
        return (raw.capable, raw.reasons)
    if isinstance(raw, Mapping):
        capable = bool(raw.get("capable", True))
        reasons = tuple(str(r).strip() for r in (raw.get("reasons") or ()) if str(r or "").strip())
        return (capable, reasons)
    return (bool(raw), ())


def _extract_capability_freshness(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, RepoCapability):
        return dict(raw.freshness) if isinstance(raw.freshness, Mapping) else None
    if isinstance(raw, Mapping):
        f = raw.get("freshness")
        return dict(f) if isinstance(f, Mapping) else None
    return None


_RELEASE_ALERT_STATUSES: frozenset[str] = frozenset(
    {"ci_failed", "deploy_failed", "rollout_failed", "await_deploy_approval"}
)
_RELEASE_ALERT_PRIORITY: dict[str, int] = {
    "ci_failed": 0,
    "rollout_failed": 1,
    "deploy_failed": 2,
    "await_deploy_approval": 3,
}
_HEX_TOKEN_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{7,64}(?![0-9a-fA-F])")


def _raw_release_id(rel: ReleaseRecord) -> str:
    raw = (rel.release_id or "").strip()
    _, unqualified = split_machine_key(raw)
    return unqualified.strip() or raw


def release_alert_triage_id(rel: ReleaseRecord) -> str:
    """Return a colon-free synthetic issue ID for triaging a release alert."""
    status = (rel.status or "").strip() or "unknown"
    sha = (rel.commit_sha or "").strip().lower()
    if sha:
        return f"release-{status}-{sha[:12]}"
    raw_id = _raw_release_id(rel).replace(":", "-") or "unknown"
    return f"release-{status}-{raw_id}"


def release_alert_dedupe_key(rel: ReleaseRecord) -> str:
    """Return the canonical `canonical_repo:triage_issue_id` dedupe key for a release alert."""
    canon_repo = canonical_repo_name(rel.repo_name, rel.repo_root, rel.machine)
    return f"{canon_repo}:{release_alert_triage_id(rel)}"


def _extract_ci_log_report_path(rollout_detail: str | None) -> str:
    text = (rollout_detail or "").strip()
    marker = "CI logs: "
    if marker not in text:
        return ""
    after = text.split(marker, 1)[1].strip()
    if not after:
        return ""
    return after.splitlines()[0].split(" | ", 1)[0].strip()


def _build_ci_logs_cmd(rel: ReleaseRecord) -> str:
    if (rel.status or "").strip() != "ci_failed":
        return ""
    slug = (rel.repo_slug or "").strip()
    sha = (rel.commit_sha or "").strip()
    if not slug or not sha:
        return ""
    machine = (rel.machine or "").strip()
    on_part = f"--on {machine} " if machine else ""
    return f"factory-ctl {on_part}ci-logs --repo {slug} --sha {sha} --json"


def _release_matches_allowlist(rel: ReleaseRecord, allow_repos: tuple[str, ...]) -> bool:
    if not allow_repos:
        return False
    canon = canonical_repo_name(rel.repo_name, rel.repo_root, rel.machine)
    _, raw_root = split_machine_key(rel.repo_root or "")
    candidates = {
        v
        for v in (
            (rel.repo_name or "").strip(),
            canon,
            (rel.repo_slug or "").strip(),
            (rel.repo_root or "").strip(),
            raw_root.strip(),
        )
        if v
    }
    return any(allowed in candidates for allowed in allow_repos)


def _text_mentions_commit_sha(text: str, commit_sha: str) -> bool:
    sha = (commit_sha or "").strip().lower()
    if len(sha) < 7 or not text:
        return False
    for match in _HEX_TOKEN_RE.finditer(text.lower()):
        if sha.startswith(match.group(0)):
            return True
    return False


def _has_existing_ci_fix_bead_or_lane(
    rel: ReleaseRecord,
    *,
    candidates: Sequence[ProactiveCandidate],
    active_lanes: Sequence[LaneRecord],
) -> bool:
    rel_canon = canonical_repo_name(rel.repo_name, rel.repo_root, rel.machine)
    raw_release_id = _raw_release_id(rel)
    triage_id = release_alert_triage_id(rel)
    sha = (rel.commit_sha or "").strip().lower()
    sha8 = sha[:8]
    release_label = f"release:{raw_release_id}" if raw_release_id else ""
    ci_fix_label = f"ci-fix:{sha8}" if len(sha8) >= 7 else ""
    _, raw_rel_lane_id = split_machine_key((rel.lane_id or "").strip())

    for cand in candidates:
        if cand.status.strip().lower() in EXCLUDED_STATUSES:
            continue
        if canonical_repo_name(cand.repo, cand.repo_path, cand.machine) != rel_canon:
            continue
        title = cand.title or ""
        labels = set(cand.labels or ())
        matched = (
            (sha and _text_mentions_commit_sha(title, sha))
            or (raw_release_id and raw_release_id in title)
            or (triage_id and triage_id in title)
            or (release_label and release_label in labels)
            or (ci_fix_label and ci_fix_label in labels)
        )
        if matched:
            return True

    for ln in active_lanes:
        if ln.status in TERMINAL_LANE_STATUSES:
            continue
        if canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine) != rel_canon:
            continue
        _, raw_ln_lane_id = split_machine_key((ln.lane_id or "").strip())
        is_originating_closeout = (ln.stage or "").strip().upper() == "CLOSEOUT" and (
            (raw_rel_lane_id and raw_ln_lane_id == raw_rel_lane_id)
            or (rel.issue_id and ln.issue_id == rel.issue_id)
        )
        if is_originating_closeout:
            continue
        if sha and any(
            _text_mentions_commit_sha(field or "", sha)
            for field in (ln.lane_id, ln.issue_id, ln.branch)
        ):
            return True
        if raw_release_id and any(
            raw_release_id in (field or "") for field in (ln.lane_id, ln.issue_id, ln.branch)
        ):
            return True
        if triage_id and any(
            triage_id in (field or "") for field in (ln.lane_id, ln.issue_id, ln.branch)
        ):
            return True
    return False


def _release_triage_suppressed(
    rel: ReleaseRecord,
    triage: ProactiveTriageRecord | None,
    ref_now: float,
) -> bool:
    if triage is None:
        return False
    if triage.bead_updated_at and rel.updated_at and triage.bead_updated_at != str(rel.updated_at):
        return False
    return triage.snooze_until <= 0 or ref_now < triage.snooze_until


def _choose_release_alert(
    existing: ReleaseRecord,
    candidate: ReleaseRecord,
    *,
    prefer_remote: bool,
    preferred_worker: str,
) -> ReleaseRecord:
    def _rank(rel: ReleaseRecord) -> tuple[int, int, int, int, float]:
        mach = (rel.machine or "").strip()
        return (
            1 if (prefer_remote and mach) else 0,
            1 if (preferred_worker and mach == preferred_worker) else 0,
            1 if (rel.repo_slug or "").strip() else 0,
            1 if (rel.rollout_detail or "").strip() else 0,
            float(rel.updated_at or 0.0),
        )

    return candidate if _rank(candidate) > _rank(existing) else existing


def detect_desktop_hardware_requirements(
    cand_or_title: ProactiveCandidate | str,
    *,
    description: str = "",
    labels: Sequence[str] = (),
) -> tuple[str, ...]:
    """Detect explicit desktop/hardware requirements from bead title, description, and labels."""
    if isinstance(cand_or_title, str):
        title_s = cand_or_title
        desc_s = description or ""
        lbls: Sequence[str] = labels
    else:
        title_s = str(getattr(cand_or_title, "title", "") or "")
        desc_s = description or str(getattr(cand_or_title, "description", "") or "")
        lbls = labels or tuple(getattr(cand_or_title, "labels", ()) or ())

    found: set[str] = set()
    for raw_label in lbls:
        norm = str(raw_label or "").strip().lower()
        if not norm:
            continue
        mapped = _DESKTOP_HARDWARE_LABELS.get(norm)
        if mapped:
            found.add(mapped)
            continue
        for tag, pattern in _DESKTOP_HARDWARE_TEXT_PATTERNS:
            if pattern.search(norm):
                found.add(tag)

    haystack = f"{title_s}\n{desc_s}".strip()
    if haystack:
        for tag, pattern in _DESKTOP_HARDWARE_TEXT_PATTERNS:
            if pattern.search(haystack):
                found.add(tag)

    return tuple(sorted(found))


def probe_local_desktop_capability(
    *,
    env: Mapping[str, str] | None = None,
    runtime_dir: Path | None = None,
    dev_dir: Path | None = None,
) -> bool:
    """Return True when the local host exposes live desktop/display/audio hardware signals."""
    active_env = os.environ if env is None else env
    if (
        str(active_env.get("WAYLAND_DISPLAY") or "").strip()
        or str(active_env.get("DISPLAY") or "").strip()
        or str(active_env.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
    ):
        return True
    session_type = str(active_env.get("XDG_SESSION_TYPE") or "").strip().lower()
    if session_type in ("wayland", "x11"):
        return True

    rt = runtime_dir
    if rt is None:
        raw_rt = str(active_env.get("XDG_RUNTIME_DIR") or "").strip()
        if raw_rt:
            rt = Path(raw_rt).expanduser()
        else:
            try:
                rt = Path(f"/run/user/{os.getuid()}")
            except AttributeError:
                rt = None
    if rt is not None and rt.is_dir():
        try:
            for entry in rt.iterdir():
                name = entry.name
                if name.startswith(("wayland-", "pipewire-", "pulse")):
                    return True
        except OSError:
            pass

    d_dir = dev_dir if dev_dir is not None else Path("/dev")
    if d_dir.is_dir():
        for marker in ("nvidia0", "nvidiactl"):
            if (d_dir / marker).exists():
                return True
    return False


def resolve_host_desktop_capability(
    machine: str,
    *,
    host_desktop_capabilities: Mapping[str, bool] | None = None,
    cfg: ProactiveConfig | None = None,
    host_capabilities: HostCapabilities | None = None,
    local_host_name: str = "",
) -> bool | None:
    """Resolve whether `machine` ('' for local) is desktop-capable (True), headless (False), or unspecified (None)."""
    mach = (machine or "").strip()
    lookup_maps: list[Mapping[str, bool]] = []
    if host_desktop_capabilities:
        lookup_maps.append(host_desktop_capabilities)
    if cfg is not None and cfg.host_desktop_capabilities:
        lookup_maps.append(cfg.host_desktop_capabilities)

    keys: list[str] = []
    if mach:
        keys.append(mach)
    else:
        keys.extend(["", "local"])
        if local_host_name.strip():
            keys.append(local_host_name.strip())
        if host_capabilities is not None and (host_capabilities.host_name or "").strip():
            hname = host_capabilities.host_name.strip()
            if hname not in keys:
                keys.append(hname)

    for mapping in lookup_maps:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                return bool(mapping[key])

    if not mach and host_capabilities is not None:
        explicit_desktop = getattr(host_capabilities, "desktop_capable", None)
        if isinstance(explicit_desktop, bool):
            return explicit_desktop
        explicit_headless = getattr(host_capabilities, "headless", None)
        if isinstance(explicit_headless, bool):
            return not explicit_headless

    return None


def _coerce_admission_result(
    raw: Any,
    *,
    category: str,
    default_reason: str,
    default_verdict: str,
    target_machine: str,
    repo_path: str,
) -> AdmissionCheckResult:
    if isinstance(raw, AdmissionCheckResult):
        return raw
    if isinstance(raw, RepoCapability):
        if raw.capable:
            return AdmissionCheckResult(admitted=True, target_machine=target_machine, repo_path=repo_path)
        reasons = tuple(raw.reasons or (default_reason,))
        return AdmissionCheckResult(
            admitted=False,
            category=category,
            reasons=reasons,
            detail=", ".join(reasons),
            triage_verdict=default_verdict,
            snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS.get(category, 24.0) * 3600.0,
            target_machine=target_machine,
            repo_path=repo_path,
        )
    if isinstance(raw, Mapping):
        admitted = bool(raw.get("admitted", raw.get("capable", raw.get("ready", True))))
        if admitted:
            return AdmissionCheckResult(admitted=True, target_machine=target_machine, repo_path=repo_path)
        raw_reasons = raw.get("reasons")
        if isinstance(raw_reasons, str):
            reasons = (raw_reasons.strip(),) if raw_reasons.strip() else (default_reason,)
        elif isinstance(raw_reasons, Sequence):
            reasons = tuple(str(r).strip() for r in raw_reasons if str(r or "").strip()) or (default_reason,)
        else:
            single = str(raw.get("reason") or "").strip()
            reasons = (single,) if single else (default_reason,)
        verdict = str(raw.get("triage_verdict") or default_verdict).strip()
        snooze_s = float(
            raw.get("snooze_seconds")
            if raw.get("snooze_seconds") is not None
            else DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS.get(category, 24.0) * 3600.0
        )
        return AdmissionCheckResult(
            admitted=False,
            category=str(raw.get("category") or category),
            reasons=reasons,
            detail=str(raw.get("detail") or ", ".join(reasons)),
            triage_verdict=verdict,
            snooze_seconds=snooze_s,
            target_machine=target_machine,
            repo_path=repo_path,
        )
    if bool(raw):
        return AdmissionCheckResult(admitted=True, target_machine=target_machine, repo_path=repo_path)
    return AdmissionCheckResult(
        admitted=False,
        category=category,
        reasons=(default_reason,),
        detail=default_reason,
        triage_verdict=default_verdict,
        snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS.get(category, 24.0) * 3600.0,
        target_machine=target_machine,
        repo_path=repo_path,
    )


def _lookup_repo_catalog_entry(
    repo_catalog: Mapping[str, Any] | Sequence[str] | set[str] | frozenset[str],
    *,
    repo: str,
    repo_path: str,
    raw_path: str,
    machine: str,
) -> tuple[bool, Any]:
    canon = canonical_repo_name(repo, repo_path, machine)
    lookup_keys = [
        k
        for k in (
            f"{machine}/{canon}" if (machine and canon) else "",
            f"{machine}:{raw_path}" if (machine and raw_path) else "",
            (repo_path or "").strip(),
            (raw_path or "").strip(),
            (repo or "").strip(),
            canon,
        )
        if k
    ]
    if isinstance(repo_catalog, Mapping):
        for key in lookup_keys:
            if key in repo_catalog:
                return (True, repo_catalog[key])
        for raw_k, val in repo_catalog.items():
            norm_k = canonical_repo_entry(str(raw_k))
            if norm_k and norm_k == canon:
                return (True, val)
        return (False, None)
    entries = tuple(str(item or "").strip() for item in repo_catalog if str(item or "").strip())
    if _repo_matches_entries(repo, entries, repo_path=repo_path, machine=machine):
        return (True, True)
    return (False, None)


DEFAULT_HEAVY_BUILD_MIN_CPU = 8
DEFAULT_HEAVY_BUILD_MIN_RAM_GB = 16.0
DEFAULT_HEAVY_BUILD_MIN_DISK_GB = 15.0
DEFAULT_FFMPEG_QSV_SMOKE_HOST = "bay-claw"
DEFAULT_WOLFI_PROXY_URL = "http://127.0.0.1:3128"
DEFAULT_WOLFI_PROXY_NOTE = (
    "BUILD_PROXY=http://127.0.0.1:3128 via SSH tunnel to ex_swiss running "
    "~/code/build-host/wolfi-proxy.py (direct packages.wolfi.dev returns 403)"
)
_HEAVY_BUILD_LABELS: frozenset[str] = frozenset(
    {"heavy-build", "heavy-docker", "wolfi-native", "native-build"}
)
_FFMPEG_QSV_PATTERN = re.compile(
    r"(?:docker/)?ffmpeg[-_]qsv|\bmedia[-_]driver\b|\bvpl[-_]gpu[-_]rt\b|\bonevpl\b",
    re.IGNORECASE,
)
_WOLFI_DOCKERFILE_PATTERN = re.compile(
    r"\bdockerfile\.wolfi\b|\bapko\b|\bmelange\b|\bheavy[\s_-]+native\b|\bnative[\s_-]+docker[\s_-]+build\b",
    re.IGNORECASE,
)
_WOLFI_TOKEN_PATTERN = re.compile(r"\bwolfi\b", re.IGNORECASE)
_NATIVE_COMPILE_PATTERN = re.compile(
    r"\b(?:build|compile|rebuild|cmake|meson|ninja|gcc|clang|llvm|rust|cargo|native)\b",
    re.IGNORECASE,
)
_BUILD_HOST_LABEL_PREFIXES: tuple[str, ...] = ("build-host:", "build_host:")


@dataclass(frozen=True)
class HeavyBuildRequirement:
    """Detected heavy native Docker/Wolfi build requirement and routing metadata."""

    profile: str
    rule_name: str
    matched_reasons: tuple[str, ...]
    prefer_hosts: tuple[str, ...] = ()
    min_cpu: int = DEFAULT_HEAVY_BUILD_MIN_CPU
    min_free_ram_gb: float = DEFAULT_HEAVY_BUILD_MIN_RAM_GB
    min_free_disk_gb: float = DEFAULT_HEAVY_BUILD_MIN_DISK_GB
    require_docker: bool = True
    require_harbor_auth: bool = False
    prevent_master_steal: bool = True
    fallback_to_master: bool = True
    requires_intel_qsv_smoke: bool = False
    hardware_smoke_host: str = ""
    extra_hints: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "rule_name": self.rule_name,
            "matched_reasons": list(self.matched_reasons),
            "prefer_hosts": list(self.prefer_hosts),
            "min_cpu": int(self.min_cpu),
            "min_free_ram_gb": float(self.min_free_ram_gb),
            "min_free_disk_gb": float(self.min_free_disk_gb),
            "require_docker": bool(self.require_docker),
            "require_harbor_auth": bool(self.require_harbor_auth),
            "prevent_master_steal": bool(self.prevent_master_steal),
            "fallback_to_master": bool(self.fallback_to_master),
            "requires_intel_qsv_smoke": bool(self.requires_intel_qsv_smoke),
            "hardware_smoke_host": self.hardware_smoke_host,
            "extra_hints": dict(self.extra_hints),
        }


def _norm_str_list(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[str] = []
    for item in raw:
        val = str(item or "").strip()
        if val and val not in out:
            out.append(val)
    return tuple(out)


def _norm_build_node_rules(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or f"rule-{idx + 1}").strip() or f"rule-{idx + 1}"
        repos = [canonical_repo_entry(r) for r in _norm_str_list(entry.get("repos"))]
        repos = [r for r in dict.fromkeys(repos) if r]
        patterns = list(_norm_str_list(entry.get("patterns")))
        labels = [lbl.lower() for lbl in _norm_str_list(entry.get("labels"))]
        prefer_hosts = list(_norm_str_list(entry.get("prefer_hosts")))
        try:
            min_cpu = max(1, int(entry.get("min_cpu", DEFAULT_HEAVY_BUILD_MIN_CPU)))
        except (TypeError, ValueError):
            min_cpu = DEFAULT_HEAVY_BUILD_MIN_CPU
        try:
            min_free_ram_gb = max(0.0, float(entry.get("min_free_ram_gb", DEFAULT_HEAVY_BUILD_MIN_RAM_GB)))
        except (TypeError, ValueError):
            min_free_ram_gb = DEFAULT_HEAVY_BUILD_MIN_RAM_GB
        try:
            min_free_disk_gb = max(0.0, float(entry.get("min_free_disk_gb", DEFAULT_HEAVY_BUILD_MIN_DISK_GB)))
        except (TypeError, ValueError):
            min_free_disk_gb = DEFAULT_HEAVY_BUILD_MIN_DISK_GB
        hints = dict(entry.get("hints")) if isinstance(entry.get("hints"), Mapping) else {}
        out.append(
            {
                "name": name,
                "repos": repos,
                "patterns": patterns,
                "labels": labels,
                "prefer_hosts": prefer_hosts,
                "min_cpu": min_cpu,
                "min_free_ram_gb": min_free_ram_gb,
                "min_free_disk_gb": min_free_disk_gb,
                "require_docker": bool(entry.get("require_docker", True)),
                "require_harbor_auth": bool(entry.get("require_harbor_auth", False)),
                "prevent_master_steal": bool(entry.get("prevent_master_steal", True)),
                "fallback_to_master": bool(entry.get("fallback_to_master", True)),
                "requires_intel_qsv_smoke": bool(entry.get("requires_intel_qsv_smoke", False)),
                "hardware_smoke_host": str(entry.get("hardware_smoke_host") or "").strip(),
                "hints": hints,
            }
        )
    return tuple(out)


def _pattern_matches_text(pattern: str, text: str) -> bool:
    pat = str(pattern or "").strip()
    if not pat:
        return False
    try:
        return re.search(pat, text, re.IGNORECASE) is not None
    except re.error:
        return pat.lower() in text.lower()


def detect_heavy_build_requirements(
    cand_or_title: ProactiveCandidate | str,
    *,
    repo: str = "",
    description: str = "",
    labels: Sequence[str] = (),
    build_node_rules: Sequence[Mapping[str, Any]] = (),
) -> HeavyBuildRequirement | None:
    """Detect heavy native Docker/Wolfi build workloads and explicit build-host directives."""
    if isinstance(cand_or_title, ProactiveCandidate):
        title = cand_or_title.title or ""
        desc = description or cand_or_title.description or ""
        raw_labels = list(cand_or_title.labels or ()) + list(labels or ())
        canon_repo = canonical_repo_name(
            repo or cand_or_title.repo,
            cand_or_title.repo_path,
            cand_or_title.machine,
        )
        repo_raw = repo or cand_or_title.repo or ""
        repo_path = cand_or_title.repo_path or ""
        machine = cand_or_title.machine or ""
    else:
        title = str(cand_or_title or "")
        desc = str(description or "")
        raw_labels = list(labels or ())
        canon_repo = canonical_repo_entry(repo) if repo else ""
        repo_raw = repo or ""
        repo_path = ""
        machine = ""

    clean_labels = [str(lbl or "").strip() for lbl in raw_labels if str(lbl or "").strip()]
    lower_labels = {lbl.lower() for lbl in clean_labels}
    text = f"{title}\n{desc}"

    explicit_hosts: list[str] = []
    for lbl in clean_labels:
        lbl_l = lbl.lower()
        for prefix in _BUILD_HOST_LABEL_PREFIXES:
            if lbl_l.startswith(prefix):
                host = lbl[len(prefix):].strip()
                if host and host not in explicit_hosts:
                    explicit_hosts.append(host)
    if explicit_hosts:
        is_ffmpeg = bool(_FFMPEG_QSV_PATTERN.search(text)) or any(
            _FFMPEG_QSV_PATTERN.search(lbl) for lbl in clean_labels
        )
        return HeavyBuildRequirement(
            profile="explicit-build-host",
            rule_name="label:build-host",
            matched_reasons=tuple(f"label:build-host:{h}" for h in explicit_hosts),
            prefer_hosts=tuple(explicit_hosts),
            min_cpu=DEFAULT_HEAVY_BUILD_MIN_CPU,
            min_free_ram_gb=DEFAULT_HEAVY_BUILD_MIN_RAM_GB,
            min_free_disk_gb=DEFAULT_HEAVY_BUILD_MIN_DISK_GB,
            require_docker=True,
            require_harbor_auth=is_ffmpeg,
            prevent_master_steal=True,
            fallback_to_master=True,
            requires_intel_qsv_smoke=is_ffmpeg,
            hardware_smoke_host=DEFAULT_FFMPEG_QSV_SMOKE_HOST if is_ffmpeg else "",
        )

    for rule in _norm_build_node_rules(build_node_rules):
        rule_repos = tuple(rule.get("repos") or ())
        if rule_repos:
            if not canon_repo and not repo_raw:
                continue
            if not _repo_matches_entries(repo_raw or canon_repo, rule_repos, repo_path=repo_path, machine=machine):
                continue
        rule_labels = set(rule.get("labels") or ())
        rule_patterns = list(rule.get("patterns") or ())
        matched_reasons: list[str] = []
        if rule_repos:
            matched_reasons.append(f"repo:{canon_repo or repo_raw}")
        if rule_labels or rule_patterns:
            label_hits = sorted(rule_labels & lower_labels)
            if label_hits:
                matched_reasons.extend(f"label:{h}" for h in label_hits)
            pat_hits = [p for p in rule_patterns if _pattern_matches_text(p, text)]
            if pat_hits:
                matched_reasons.extend(f"pattern:{p}" for p in pat_hits)
            if not label_hits and not pat_hits:
                continue
        return HeavyBuildRequirement(
            profile="custom-rule",
            rule_name=str(rule.get("name") or "custom-rule"),
            matched_reasons=tuple(matched_reasons or [f"rule:{rule.get('name')}"]),
            prefer_hosts=tuple(rule.get("prefer_hosts") or ()),
            min_cpu=int(rule.get("min_cpu", DEFAULT_HEAVY_BUILD_MIN_CPU)),
            min_free_ram_gb=float(rule.get("min_free_ram_gb", DEFAULT_HEAVY_BUILD_MIN_RAM_GB)),
            min_free_disk_gb=float(rule.get("min_free_disk_gb", DEFAULT_HEAVY_BUILD_MIN_DISK_GB)),
            require_docker=bool(rule.get("require_docker", True)),
            require_harbor_auth=bool(rule.get("require_harbor_auth", False)),
            prevent_master_steal=bool(rule.get("prevent_master_steal", True)),
            fallback_to_master=bool(rule.get("fallback_to_master", True)),
            requires_intel_qsv_smoke=bool(rule.get("requires_intel_qsv_smoke", False)),
            hardware_smoke_host=str(rule.get("hardware_smoke_host") or ""),
            extra_hints=dict(rule.get("hints") or {}),
        )

    ffmpeg_match = _FFMPEG_QSV_PATTERN.search(text)
    ffmpeg_label_match = next((lbl for lbl in clean_labels if _FFMPEG_QSV_PATTERN.search(lbl)), None)
    if ffmpeg_match or ffmpeg_label_match:
        reasons = []
        if ffmpeg_match:
            reasons.append(f"pattern:{ffmpeg_match.group(0).lower()}")
        if ffmpeg_label_match:
            reasons.append(f"label:{ffmpeg_label_match.lower()}")
        return HeavyBuildRequirement(
            profile="ffmpeg-qsv",
            rule_name="builtin:ffmpeg-qsv",
            matched_reasons=tuple(reasons),
            min_cpu=DEFAULT_HEAVY_BUILD_MIN_CPU,
            min_free_ram_gb=DEFAULT_HEAVY_BUILD_MIN_RAM_GB,
            min_free_disk_gb=DEFAULT_HEAVY_BUILD_MIN_DISK_GB,
            require_docker=True,
            require_harbor_auth=True,
            prevent_master_steal=True,
            fallback_to_master=True,
            requires_intel_qsv_smoke=True,
            hardware_smoke_host=DEFAULT_FFMPEG_QSV_SMOKE_HOST,
        )

    heavy_label_hits = sorted(_HEAVY_BUILD_LABELS & lower_labels)
    if heavy_label_hits:
        return HeavyBuildRequirement(
            profile="heavy-native-build",
            rule_name="builtin:heavy-native-build",
            matched_reasons=tuple(f"label:{h}" for h in heavy_label_hits),
            min_cpu=DEFAULT_HEAVY_BUILD_MIN_CPU,
            min_free_ram_gb=DEFAULT_HEAVY_BUILD_MIN_RAM_GB,
            min_free_disk_gb=DEFAULT_HEAVY_BUILD_MIN_DISK_GB,
            require_docker=True,
            require_harbor_auth=False,
            prevent_master_steal=True,
            fallback_to_master=True,
        )

    wolfi_df_match = _WOLFI_DOCKERFILE_PATTERN.search(text)
    if wolfi_df_match:
        return HeavyBuildRequirement(
            profile="heavy-native-build",
            rule_name="builtin:heavy-native-build",
            matched_reasons=(f"pattern:{wolfi_df_match.group(0).lower()}",),
            min_cpu=DEFAULT_HEAVY_BUILD_MIN_CPU,
            min_free_ram_gb=DEFAULT_HEAVY_BUILD_MIN_RAM_GB,
            min_free_disk_gb=DEFAULT_HEAVY_BUILD_MIN_DISK_GB,
            require_docker=True,
            require_harbor_auth=False,
            prevent_master_steal=True,
            fallback_to_master=True,
        )

    comp_m = _NATIVE_COMPILE_PATTERN.search(text)
    if _WOLFI_TOKEN_PATTERN.search(text) and comp_m:
        return HeavyBuildRequirement(
            profile="heavy-native-build",
            rule_name="builtin:heavy-native-build",
            matched_reasons=("pattern:wolfi", f"pattern:{comp_m.group(0).lower()}"),
            min_cpu=DEFAULT_HEAVY_BUILD_MIN_CPU,
            min_free_ram_gb=DEFAULT_HEAVY_BUILD_MIN_RAM_GB,
            min_free_disk_gb=DEFAULT_HEAVY_BUILD_MIN_DISK_GB,
            require_docker=True,
            require_harbor_auth=False,
            prevent_master_steal=True,
            fallback_to_master=True,
        )

    return None


def coerce_host_resources(
    raw: HostResources | Mapping[str, Any] | HostCapabilities | None,
) -> HostResources | None:
    """Coerce `HostResources`, `HostCapabilities`, or a raw mapping into `HostResources`."""
    if raw is None:
        return None
    if isinstance(raw, HostResources):
        return raw
    if isinstance(raw, HostCapabilities):
        return host_resources_from_capabilities(raw)
    if isinstance(raw, Mapping):
        return HostResources.from_dict(raw)
    return None


def _resources_meet_thresholds(res: HostResources | None, heavy_req: HeavyBuildRequirement) -> bool:
    if res is None:
        return False
    if res.cpu_count < heavy_req.min_cpu:
        return False
    if res.free_ram_gb is not None and res.free_ram_gb < heavy_req.min_free_ram_gb:
        return False
    if res.free_disk_gb is not None and res.free_disk_gb < heavy_req.min_free_disk_gb:
        return False
    if heavy_req.require_docker and res.docker_daemon_ok is False:
        return False
    if heavy_req.require_harbor_auth and res.docker_registry_auth is False:
        return False
    return True


def _worker_rank_key(
    worker: str,
    *,
    orig_idx: int,
    heavy_req: HeavyBuildRequirement,
    worker_res: HostResources | None,
    preferred_worker: str = "",
) -> tuple[Any, ...]:
    prefer_match = (
        len(heavy_req.prefer_hosts) - heavy_req.prefer_hosts.index(worker)
        if worker in heavy_req.prefer_hosts
        else 0
    )
    if heavy_req.require_docker:
        if worker_res is not None and worker_res.docker_daemon_ok is True:
            docker_score = 2
        elif worker_res is None or worker_res.docker_daemon_ok is None:
            docker_score = 1
        else:
            docker_score = 0
    else:
        docker_score = 2
    if heavy_req.require_harbor_auth:
        if worker_res is not None and worker_res.docker_registry_auth is True:
            harbor_score = 2
        elif worker_res is None or worker_res.docker_registry_auth is None:
            harbor_score = 1
        else:
            harbor_score = 0
    else:
        harbor_score = 1
    meets_thresholds = 1 if _resources_meet_thresholds(worker_res, heavy_req) else 0
    cpu_count = int(worker_res.cpu_count) if worker_res is not None else 0
    free_ram = float(worker_res.free_ram_gb) if (worker_res is not None and worker_res.free_ram_gb is not None) else -1.0
    free_disk = float(worker_res.free_disk_gb) if (worker_res is not None and worker_res.free_disk_gb is not None) else -1.0
    pref_score = 1 if (preferred_worker and worker == preferred_worker) else 0
    return (
        prefer_match,
        docker_score,
        harbor_score,
        meets_thresholds,
        cpu_count,
        free_ram,
        free_disk,
        pref_score,
        -orig_idx,
    )


def worker_beats_local_for_heavy_build(
    worker: str,
    *,
    heavy_req: HeavyBuildRequirement,
    worker_res: HostResources | None,
    local_res: HostResources | None,
) -> bool:
    """Return True when `worker` is strictly preferred over local Master HQ for `heavy_req`."""
    if heavy_req.require_docker and worker_res is not None and worker_res.docker_daemon_ok is False:
        if not (local_res is not None and local_res.docker_daemon_ok is False and worker in heavy_req.prefer_hosts):
            return False
    if worker in heavy_req.prefer_hosts:
        return True
    if worker_res is None or local_res is None:
        return True
    if heavy_req.require_docker and worker_res.docker_daemon_ok is True and local_res.docker_daemon_ok is False:
        return True
    if heavy_req.require_harbor_auth and worker_res.docker_registry_auth is True and local_res.docker_registry_auth is False:
        return True
    worker_meets = _resources_meet_thresholds(worker_res, heavy_req)
    local_meets = _resources_meet_thresholds(local_res, heavy_req)
    if worker_meets and not local_meets:
        return True
    if worker_res.cpu_count > local_res.cpu_count:
        return True
    if worker_res.cpu_count == local_res.cpu_count:
        if (
            worker_res.free_ram_gb is not None
            and local_res.free_ram_gb is not None
            and worker_res.free_ram_gb >= local_res.free_ram_gb + 4.0
        ):
            return True
    return False


def rank_workers_for_heavy_build(
    workers: Sequence[str],
    *,
    heavy_req: HeavyBuildRequirement,
    worker_resources: Mapping[str, HostResources | Mapping[str, Any]] | None = None,
    preferred_worker: str = "",
) -> tuple[str, ...]:
    """Deterministically rank candidate workers for `heavy_req` highest-fit first."""
    deduped = list(dict.fromkeys(w for w in workers if w))
    res_map = worker_resources or {}
    scored = [
        (
            _worker_rank_key(
                w,
                orig_idx=idx,
                heavy_req=heavy_req,
                worker_res=coerce_host_resources(res_map.get(w)),
                preferred_worker=preferred_worker,
            ),
            w,
        )
        for idx, w in enumerate(deduped)
    ]
    scored.sort(key=lambda item: item[0], reverse=True)
    return tuple(w for _key, w in scored)


def build_routing_hints(
    heavy_req: HeavyBuildRequirement,
    *,
    target_host: str = "",
    host_resources: HostResources | Mapping[str, Any] | HostCapabilities | None = None,
    fallback_used: bool = False,
    fallback_reason: str = "",
    routed_by: str = "",
) -> dict[str, Any]:
    """Build actionable `.factory/task.json` `routing_hints` aligned with `kube-6hzgm` (`58721457`)."""
    res = coerce_host_resources(host_resources)
    cpu_count = int(res.cpu_count) if res is not None else 0
    if cpu_count >= 12:
        recommended_build_jobs: int | None = min(12, max(8, cpu_count // 2))
        build_jobs_note = f"Pass BUILD_JOBS={recommended_build_jobs} on {target_host or 'build host'} ({cpu_count} vCPU)."
    elif cpu_count >= 8:
        recommended_build_jobs = max(4, cpu_count // 2)
        build_jobs_note = f"Pass BUILD_JOBS={recommended_build_jobs} on {target_host or 'build host'} ({cpu_count} vCPU)."
    else:
        recommended_build_jobs = None
        build_jobs_note = (
            "Omit BUILD_JOBS to preserve docker/ffmpeg-qsv/build.sh default (2) and BuildKit cache keys."
            if heavy_req.profile == "ffmpeg-qsv"
            else "Use default build parallelism on low-CPU host."
        )

    hints: dict[str, Any] = {
        "profile": heavy_req.profile,
        "rule_name": heavy_req.rule_name,
        "matched_reasons": list(heavy_req.matched_reasons),
        "target_host": target_host,
        "routed_by": routed_by,
        "fallback_used": bool(fallback_used),
        "fallback_reason": fallback_reason,
        "recommended_build_jobs": recommended_build_jobs,
        "build_jobs_note": build_jobs_note,
    }
    if res is not None:
        hints["target_resources"] = res.to_dict()

    is_wolfi_related = heavy_req.profile == "ffmpeg-qsv" or any(
        "wolfi" in r.lower() or "apko" in r.lower() or "melange" in r.lower()
        for r in heavy_req.matched_reasons
    )
    if is_wolfi_related:
        hints["wolfi_proxy_url"] = DEFAULT_WOLFI_PROXY_URL
        hints["wolfi_proxy"] = DEFAULT_WOLFI_PROXY_NOTE

    if heavy_req.requires_intel_qsv_smoke:
        smoke_host = heavy_req.hardware_smoke_host or DEFAULT_FFMPEG_QSV_SMOKE_HOST
        hints["hardware_smoke_host"] = smoke_host
        target_qsv = res.intel_qsv_capable if res is not None else None
        if target_qsv is True:
            hints["hardware_smoke_handoff"] = (
                f"Target host {target_host or smoke_host} exposes Intel QSV (/dev/dri/renderD128); "
                "run hardware_smoke.py locally before updating streaming/ deploy pins."
            )
        elif target_qsv is False or (target_host and target_host != smoke_host):
            hints["hardware_smoke_handoff"] = (
                f"Target host {target_host or 'build-host'} lacks Intel QSV (/dev/dri/renderD128 is non-Intel or absent); "
                f"run build + static smoke + unfiltered Trivy here, then validate Intel QSV hardware_smoke.py on "
                f"{smoke_host} /dev/dri/renderD128 via `docker save | ssh {smoke_host} docker load` "
                "(or immutable pre-pin publish) before updating streaming/ deploy pins (kube-lvl47 58721457)."
            )
        else:
            hints["hardware_smoke_handoff"] = (
                f"Verify Intel QSV availability before hardware_smoke.py; run on {smoke_host} /dev/dri/renderD128 "
                "if target host lacks Intel QSV (kube-lvl47 58721457)."
            )

    if heavy_req.extra_hints:
        hints.update(heavy_req.extra_hints)
    return hints


def check_repo_readiness(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    repo_catalog: Mapping[str, Any] | Sequence[str] | set[str] | frozenset[str] | None = None,
    local_issue_paths: Mapping[tuple[str, str], str] | None = None,
    worker_issue_paths: Mapping[str, Mapping[tuple[str, str], str]] | None = None,
    worker_repo_paths: Mapping[str, Mapping[str, str]] | None = None,
    require_beads: bool = True,
    require_local_exists: bool = True,
    repo_readiness_fn: Callable[[ProactiveCandidate], AdmissionCheckResult | RepoCapability | Mapping[str, Any] | bool] | None = None,
) -> AdmissionCheckResult:
    """Verify the target repo exists in catalog / on target machine and is beads-onboarded."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()
    canon_repo = canonical_repo_name(cand.repo, cand.repo_path, eff_machine)
    snooze_s = DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["repo_not_ready"] * 3600.0

    if repo_readiness_fn is not None:
        return _coerce_admission_result(
            repo_readiness_fn(cand),
            category="repo_not_ready",
            default_reason="repo_not_ready",
            default_verdict="manual_decision",
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if not eff_path:
        return AdmissionCheckResult(
            admitted=False,
            category="repo_not_ready",
            reasons=("missing_repo_path",),
            detail=f"Candidate {cand.issue_id} has no repository path",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if repo_catalog is not None:
        found, entry = _lookup_repo_catalog_entry(
            repo_catalog,
            repo=cand.repo,
            repo_path=cand.repo_path,
            raw_path=eff_path,
            machine=eff_machine,
        )
        if not found:
            return AdmissionCheckResult(
                admitted=False,
                category="repo_not_ready",
                reasons=(f"repo_not_in_catalog:{canon_repo or eff_path}",),
                detail=f"Repository {canon_repo or eff_path} is not registered in factory repo catalog",
                triage_verdict="manual_decision",
                snooze_seconds=snooze_s,
                target_machine=eff_machine,
                repo_path=eff_path,
            )
        if isinstance(entry, RepoCapability):
            if not entry.capable or (require_beads and not entry.has_beads):
                reasons = list(entry.reasons)
                if require_beads and not entry.has_beads and "repo_missing_beads" not in reasons and "missing_beads" not in reasons:
                    reasons.append("repo_missing_beads")
                return AdmissionCheckResult(
                    admitted=False,
                    category="repo_not_ready",
                    reasons=tuple(reasons or ["repo_not_ready"]),
                    detail=f"Repository {canon_repo} failed catalog readiness: {', '.join(reasons or ['repo_not_ready'])}",
                    triage_verdict="manual_decision",
                    snooze_seconds=snooze_s,
                    target_machine=eff_machine,
                    repo_path=eff_path,
                )
        elif isinstance(entry, Mapping):
            entry_reasons: list[str] = []
            if entry.get("exists") is False:
                entry_reasons.append("repo_not_found")
            if require_beads and (entry.get("has_beads") is False or entry.get("onboarded") is False):
                entry_reasons.append("repo_missing_beads")
            if entry.get("capable") is False or entry.get("ready") is False:
                raw_r = entry.get("reasons")
                if isinstance(raw_r, Sequence) and not isinstance(raw_r, str):
                    entry_reasons.extend(str(r).strip() for r in raw_r if str(r or "").strip())
                elif not entry_reasons:
                    entry_reasons.append("repo_not_ready")
            if entry_reasons:
                dedup = tuple(dict.fromkeys(entry_reasons))
                return AdmissionCheckResult(
                    admitted=False,
                    category="repo_not_ready",
                    reasons=dedup,
                    detail=f"Repository {canon_repo} not ready in catalog: {', '.join(dedup)}",
                    triage_verdict="manual_decision",
                    snooze_seconds=snooze_s,
                    target_machine=eff_machine,
                    repo_path=eff_path,
                )
        elif entry is False:
            return AdmissionCheckResult(
                admitted=False,
                category="repo_not_ready",
                reasons=(f"repo_unonboarded:{canon_repo or eff_path}",),
                detail=f"Repository {canon_repo or eff_path} is marked un-onboarded in catalog",
                triage_verdict="manual_decision",
                snooze_seconds=snooze_s,
                target_machine=eff_machine,
                repo_path=eff_path,
            )

    if eff_machine:
        has_issue_map = worker_issue_paths is not None and eff_machine in worker_issue_paths
        has_repo_map = worker_repo_paths is not None and eff_machine in worker_repo_paths
        if has_issue_map or has_repo_map:
            worker_map = (worker_issue_paths.get(eff_machine) or {}) if has_issue_map else {}
            repo_map = (worker_repo_paths.get(eff_machine) or {}) if has_repo_map else {}
            if (worker_map or repo_map) and (canon_repo, cand.issue_id) not in worker_map:
                worker_repos = {k[0] for k in worker_map} | set(repo_map.keys())
                if canon_repo not in worker_repos:
                    return AdmissionCheckResult(
                        admitted=False,
                        category="repo_not_ready",
                        reasons=(f"repo_not_on_target_worker:{eff_machine}",),
                        detail=f"Repository {canon_repo} is not present on target worker {eff_machine}",
                        triage_verdict="manual_decision",
                        snooze_seconds=snooze_s,
                        target_machine=eff_machine,
                        repo_path=eff_path,
                    )
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    if local_issue_paths is not None and local_issue_paths and repo_catalog is not None:
        local_repos = {k[0] for k in local_issue_paths}
        if canon_repo and canon_repo not in local_repos and (canon_repo, cand.issue_id) not in local_issue_paths:
            pass

    path_obj = Path(eff_path).expanduser()
    if path_obj.exists():
        if not path_obj.is_dir():
            return AdmissionCheckResult(
                admitted=False,
                category="repo_not_ready",
                reasons=("repo_path_not_a_directory",),
                detail=f"Repository path is not a directory: {path_obj}",
                triage_verdict="manual_decision",
                snooze_seconds=snooze_s,
                target_machine="",
                repo_path=str(path_obj),
            )
        if require_beads and not has_onboarded_beads(path_obj):
            return AdmissionCheckResult(
                admitted=False,
                category="repo_not_ready",
                reasons=("repo_missing_beads",),
                detail=f"Repository {canon_repo or path_obj.name} at {path_obj} lacks .beads/ (un-onboarded)",
                triage_verdict="manual_decision",
                snooze_seconds=snooze_s,
                target_machine="",
                repo_path=str(path_obj),
            )
    elif require_local_exists:
        return AdmissionCheckResult(
            admitted=False,
            category="repo_not_ready",
            reasons=("repo_not_found",),
            detail=f"Repository path does not exist locally: {path_obj}",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            target_machine="",
            repo_path=str(path_obj),
        )

    return AdmissionCheckResult(admitted=True, target_machine="", repo_path=eff_path)


def check_host_hardware_capability(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    host_desktop_capabilities: Mapping[str, bool] | None = None,
    cfg: ProactiveConfig | None = None,
    host_capabilities: HostCapabilities | None = None,
    local_host_name: str = "",
    unknown_policy: str | None = None,
    no_desktop_worker_online: bool = False,
) -> AdmissionCheckResult:
    """Verify the target host satisfies explicit desktop/hardware requirements detected in `cand`."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    reqs = detect_desktop_hardware_requirements(cand)
    if not reqs:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=raw_path or cand.repo_path)

    desktop_cap = resolve_host_desktop_capability(
        eff_machine,
        host_desktop_capabilities=host_desktop_capabilities,
        cfg=cfg,
        host_capabilities=host_capabilities,
        local_host_name=local_host_name,
    )
    snooze_s = DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["desktop_hardware_required"] * 3600.0
    req_csv = ",".join(reqs)

    if desktop_cap is True:
        return AdmissionCheckResult(
            admitted=True,
            hardware_requirements=reqs,
            target_machine=eff_machine,
            repo_path=raw_path or cand.repo_path,
        )

    if desktop_cap is False:
        reason_code = (
            f"no_desktop_capable_host_online:{req_csv}"
            if no_desktop_worker_online
            else f"headless_host_missing_hardware:{req_csv}"
        )
        host_label = eff_machine or (host_capabilities.host_name if host_capabilities else "") or "local"
        return AdmissionCheckResult(
            admitted=False,
            category="desktop_hardware_required",
            reasons=(reason_code,),
            detail=f"Bead {cand.issue_id} requires desktop/hardware ({req_csv}) unavailable on headless host {host_label}",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            hardware_requirements=reqs,
            target_machine=eff_machine,
            repo_path=raw_path or cand.repo_path,
        )

    eff_policy = (
        (unknown_policy or (cfg.unknown_desktop_host_policy if cfg is not None else "allow")).strip().lower()
    )
    if eff_policy == "defer":
        return AdmissionCheckResult(
            admitted=False,
            category="desktop_hardware_required",
            reasons=(f"host_desktop_capability_unknown:{req_csv}",),
            detail=f"Bead {cand.issue_id} requires desktop/hardware ({req_csv}) and target host capability is unspecified",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            hardware_requirements=reqs,
            target_machine=eff_machine,
            repo_path=raw_path or cand.repo_path,
        )

    return AdmissionCheckResult(
        admitted=True,
        hardware_requirements=reqs,
        target_machine=eff_machine,
        repo_path=raw_path or cand.repo_path,
    )


def check_fresh_bead_status(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    bead_status_fn: Callable[[ProactiveCandidate], str | Mapping[str, Any] | tuple[str | None, str | None] | None] | None = None,
    allow_remote_probe: bool = False,
    timeout: float = 8.0,
) -> AdmissionCheckResult:
    """Verify right before spawn that `cand` is still open/actionable (fail-open on transient `bd` errors)."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()

    live_status: str | None = None
    if bead_status_fn is not None:
        try:
            probe = bead_status_fn(cand)
        except Exception:
            probe = None
        if isinstance(probe, str):
            live_status = probe.strip().lower() or None
        elif isinstance(probe, tuple) and probe:
            live_status = str(probe[0] or "").strip().lower() or None
        elif isinstance(probe, Mapping):
            raw_st = probe.get("status")
            if raw_st is None and isinstance(probe.get("bead"), Mapping):
                raw_st = probe["bead"].get("status")
            live_status = str(raw_st or "").strip().lower() or None
    elif not eff_machine:
        if eff_path:
            live_status, _err = get_fresh_bead_status(eff_path, cand.issue_id, timeout=timeout)
    elif allow_remote_probe and eff_path:
        try:
            remote_res = run_remote_factory_json(
                eff_machine,
                ["bead", "inspect", "--repo", eff_path, cand.issue_id, "--commits", "1"],
                timeout_s=timeout,
            )
            if isinstance(remote_res, Mapping):
                bead_obj = remote_res.get("bead")
                if isinstance(bead_obj, Mapping):
                    live_status = str(bead_obj.get("status") or "").strip().lower() or None
        except Exception:
            live_status = None

    if not live_status:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    if live_status in ACTIONABLE_BEAD_STATUSES:
        return AdmissionCheckResult(
            admitted=True,
            fresh_status=live_status,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if live_status in TERMINAL_BEAD_STATUSES:
        return AdmissionCheckResult(
            admitted=False,
            category="bead_not_open",
            reasons=(f"bead_already_resolved:{live_status}",),
            detail=f"Bead {cand.issue_id} is already {live_status} on fresh check",
            triage_verdict="stale",
            snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["bead_not_open"] * 3600.0,
            fresh_status=live_status,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    return AdmissionCheckResult(
        admitted=False,
        category="bead_not_open",
        reasons=(f"bead_not_actionable:{live_status}",),
        detail=f"Bead {cand.issue_id} is currently {live_status} (not open/ready)",
        triage_verdict="",
        snooze_seconds=0.0,
        fresh_status=live_status,
        target_machine=eff_machine,
        repo_path=eff_path,
    )


def _closed_ts_for_issue(
    canon_repo: str,
    issue_id: str,
    closed_issues: Mapping[str, str] | None,
) -> str | None:
    if not closed_issues or not issue_id:
        return None
    if canon_repo and f"{canon_repo}:{issue_id}" in closed_issues:
        return closed_issues[f"{canon_repo}:{issue_id}"]
    if issue_id in closed_issues:
        return closed_issues[issue_id]
    return None


def _is_issue_closed_in_map(
    canon_repo: str,
    issue_id: str,
    closed_issues: Mapping[str, str] | None,
) -> bool:
    return _closed_ts_for_issue(canon_repo, issue_id, closed_issues) is not None


def _parse_dep_entry(entry: Any) -> tuple[str, str, str, str]:
    if isinstance(entry, Mapping):
        dep_id = str(entry.get("id") or entry.get("issue_id") or entry.get("target") or "").strip()
        dep_type = str(entry.get("dependency_type") or entry.get("type") or "").strip().lower()
        dep_status = str(entry.get("status") or "").strip().lower()
        dep_issue_type = str(entry.get("issue_type") or "").strip().lower()
        if not dep_issue_type and dep_type == "epic":
            dep_issue_type = "epic"
        return (dep_id, dep_type, dep_status, dep_issue_type)
    if isinstance(entry, str):
        raw = entry.strip()
        if not raw:
            return ("", "", "", "")
        if ":" in raw:
            prefix, rest = raw.split(":", 1)
            prefix_l = prefix.strip().lower()
            if prefix_l in _NON_BLOCKING_DEP_TYPES or prefix_l in _BLOCKING_DEP_TYPES:
                tail = rest.strip()
                if " " in tail:
                    tail = tail.split(" ", 1)[0].strip()
                return (tail, prefix_l, "", "")
        return (raw, "", "", "")
    return ("", "", "", "")


def extract_open_blocking_dependencies(
    cand: ProactiveCandidate,
    *,
    raw_bead: Mapping[str, Any] | None = None,
    known_statuses: Mapping[str, str] | None = None,
    closed_issues: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Extract open blocking dependency IDs for `cand`, ignoring parent-child/related/dependents."""
    canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
    parent_id = str((raw_bead or {}).get("parent") or "").strip()

    def _resolve_status(dep_id: str, explicit_status: str) -> str:
        if explicit_status:
            return explicit_status.strip().lower()
        if _is_issue_closed_in_map(canon_repo, dep_id, closed_issues):
            return "closed"
        if known_statuses:
            if dep_id in known_statuses and str(known_statuses[dep_id] or "").strip():
                return str(known_statuses[dep_id]).strip().lower()
            if canon_repo:
                ck = f"{canon_repo}:{dep_id}"
                if ck in known_statuses and str(known_statuses[ck] or "").strip():
                    return str(known_statuses[ck]).strip().lower()
        return ""

    blockers: list[str] = []
    seen: set[str] = set()

    def _record_blocker(dep_id: str) -> None:
        if dep_id and dep_id != cand.issue_id and dep_id not in seen:
            seen.add(dep_id)
            blockers.append(dep_id)

    for source_items in (cand.blocked_by or (), (raw_bead or {}).get("blocked_by") or ()):
        if not isinstance(source_items, (list, tuple, set)):
            continue
        for entry in source_items:
            dep_id, dep_type, dep_status, dep_issue_type = _parse_dep_entry(entry)
            if not dep_id or dep_id == cand.issue_id:
                continue
            if dep_type in _NON_BLOCKING_DEP_TYPES:
                continue
            if not dep_type and dep_issue_type == "epic":
                continue
            if dep_type == "epic":
                continue
            if dep_id == parent_id and not dep_type:
                continue
            st = _resolve_status(dep_id, dep_status)
            if st in TERMINAL_BEAD_STATUSES:
                continue
            _record_blocker(dep_id)

    raw_deps = (raw_bead or {}).get("dependencies")
    if isinstance(raw_deps, (list, tuple)):
        for entry in raw_deps:
            dep_id, dep_type, dep_status, dep_issue_type = _parse_dep_entry(entry)
            if not dep_id or dep_id == cand.issue_id:
                continue
            if dep_type in _NON_BLOCKING_DEP_TYPES:
                continue
            if dep_id == parent_id and not dep_type:
                continue
            st = _resolve_status(dep_id, dep_status)
            if not st or st in TERMINAL_BEAD_STATUSES:
                continue
            if dep_type in _BLOCKING_DEP_TYPES:
                _record_blocker(dep_id)
            elif not dep_type and dep_issue_type != "epic" and dep_id != parent_id:
                _record_blocker(dep_id)

    from lib.repo_init_onboard import parse_ci_onboarding_prerequisites

    raw_labels = (raw_bead or {}).get("labels")
    merged_labels: list[str] = list(cand.labels or ())
    if isinstance(raw_labels, (list, tuple)):
        for lbl in raw_labels:
            lbl_s = str(lbl or "").strip()
            if lbl_s and lbl_s not in merged_labels:
                merged_labels.append(lbl_s)
    ci_prereqs = parse_ci_onboarding_prerequisites(
        title=str((raw_bead or {}).get("title") or cand.title or ""),
        description="\n".join(
            p for p in (str(cand.description or ""), str((raw_bead or {}).get("description") or "")) if p
        ),
        notes="\n".join(
            p for p in (str(cand.notes or ""), str((raw_bead or {}).get("notes") or "")) if p
        ),
        labels=merged_labels,
        repo=canon_repo,
    )
    for prereq_repo, prereq_id in ci_prereqs.get("blocked_by_repos") or ():
        key = f"{prereq_repo}:{prereq_id}"
        if _is_issue_closed_in_map(prereq_repo, prereq_id, closed_issues):
            continue
        resolved_st = ""
        if known_statuses:
            if key in known_statuses and str(known_statuses[key] or "").strip():
                resolved_st = str(known_statuses[key]).strip().lower()
            elif prereq_id in known_statuses and str(known_statuses[prereq_id] or "").strip():
                resolved_st = str(known_statuses[prereq_id]).strip().lower()
        if resolved_st in TERMINAL_BEAD_STATUSES:
            continue
        _record_blocker(key)

    return tuple(blockers)


def check_ci_onboarding_prerequisites(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    raw_bead: Mapping[str, Any] | None = None,
    known_statuses: Mapping[str, str] | None = None,
    closed_issues: Mapping[str, str] | None = None,
    prereq_status_fn: Callable[[str, str], str | Mapping[str, Any] | None] | None = None,
    ci_readiness_fn: Callable[[str], Mapping[str, Any]] | None = None,
    check_live_readiness: bool = False,
) -> AdmissionCheckResult:
    """Fail-closed prerequisite gate for `new-repo` CI onboarding beads."""
    from lib.repo_init_alerts import scrub_repo_init_secrets
    from lib.repo_init_onboard import check_ci_readiness, parse_ci_onboarding_prerequisites

    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()
    canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)

    raw_labels = (raw_bead or {}).get("labels")
    merged_labels: list[str] = list(cand.labels or ())
    if isinstance(raw_labels, (list, tuple)):
        for lbl in raw_labels:
            lbl_s = str(lbl or "").strip()
            if lbl_s and lbl_s not in merged_labels:
                merged_labels.append(lbl_s)

    parsed = parse_ci_onboarding_prerequisites(
        title=str((raw_bead or {}).get("title") or cand.title or ""),
        description="\n".join(
            p for p in (str(cand.description or ""), str((raw_bead or {}).get("description") or "")) if p
        ),
        notes="\n".join(
            p for p in (str(cand.notes or ""), str((raw_bead or {}).get("notes") or "")) if p
        ),
        labels=merged_labels,
        repo=canon_repo,
    )
    if not parsed.get("is_ci_onboarding"):
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    blocked_by_repos: tuple[tuple[str, str], ...] = tuple(parsed.get("blocked_by_repos") or ())
    blocking_keys: list[str] = []
    reasons: list[str] = []
    for prereq_repo, prereq_id in blocked_by_repos:
        dep_key = f"{prereq_repo}:{prereq_id}"
        if _is_issue_closed_in_map(prereq_repo, prereq_id, closed_issues):
            continue
        status_val = ""
        if known_statuses:
            if dep_key in known_statuses and str(known_statuses[dep_key] or "").strip():
                status_val = str(known_statuses[dep_key]).strip().lower()
            elif prereq_id in known_statuses and str(known_statuses[prereq_id] or "").strip():
                status_val = str(known_statuses[prereq_id]).strip().lower()
        if not status_val and prereq_status_fn is not None:
            try:
                probe = prereq_status_fn(prereq_repo, prereq_id)
            except Exception:
                probe = None
            if isinstance(probe, str):
                status_val = probe.strip().lower()
            elif isinstance(probe, Mapping):
                status_val = str(probe.get("status") or "").strip().lower()
        if status_val in TERMINAL_BEAD_STATUSES:
            continue
        blocking_keys.append(dep_key)
        if status_val:
            reasons.append(f"upstream_bead_open:{dep_key}")
        else:
            reasons.append(f"upstream_bead_unverified:{dep_key}")

    snooze_s = DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["ci_prerequisites_missing"] * 3600.0
    if blocking_keys:
        return AdmissionCheckResult(
            admitted=False,
            category="ci_prerequisites_missing",
            reasons=tuple(reasons),
            detail=(
                f"CI onboarding bead {cand.issue_id} waits for upstream prerequisite(s): "
                + ", ".join(blocking_keys)
            ),
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            blocking_dependencies=tuple(blocking_keys),
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if ci_readiness_fn is None and not check_live_readiness:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    target_repo = str(parsed.get("target_repo") or "").strip()
    if not target_repo:
        if "/" in str(cand.repo or ""):
            target_repo = str(cand.repo).strip()
        elif canon_repo:
            target_repo = f"nevalions/{canon_repo}"

    if not target_repo:
        return AdmissionCheckResult(
            admitted=False,
            category="ci_prerequisites_missing",
            reasons=("ci_readiness_check_failed:missing_target_repo",),
            detail=f"CI onboarding bead {cand.issue_id} has no verifiable target repository slug",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    try:
        readiness = ci_readiness_fn(target_repo) if ci_readiness_fn is not None else check_ci_readiness(target_repo)
    except Exception as exc:
        err = scrub_repo_init_secrets(str(exc))
        return AdmissionCheckResult(
            admitted=False,
            category="ci_prerequisites_missing",
            reasons=(f"ci_readiness_check_failed:{err[:120]}",),
            detail=f"Forgejo CI readiness check failed for {target_repo}: {err[:200]}",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if not isinstance(readiness, Mapping):
        return AdmissionCheckResult(
            admitted=False,
            category="ci_prerequisites_missing",
            reasons=("ci_readiness_check_failed:malformed_result",),
            detail=f"Forgejo CI readiness check returned non-mapping result for {target_repo}",
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    if readiness.get("ready") is True:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    ci_reasons: list[str] = []
    if readiness.get("ok") is False:
        err_code = str(readiness.get("error_code") or readiness.get("error") or "not_ready").strip()
        ci_reasons.append(f"ci_readiness_check_failed:{scrub_repo_init_secrets(err_code)[:120]}")
    for s_name in readiness.get("missing_secrets") or ():
        s_clean = str(s_name or "").strip().upper()
        if s_clean:
            ci_reasons.append(f"missing_forgejo_secret:{s_clean}")
    for v_name in readiness.get("missing_variables") or ():
        v_clean = str(v_name or "").strip().upper()
        if v_clean:
            ci_reasons.append(f"missing_forgejo_variable:{v_clean}")
    if not ci_reasons:
        fallback_reason = scrub_repo_init_secrets(str(readiness.get("reason") or "not_ready"))[:120]
        ci_reasons.append(f"ci_readiness_check_failed:{fallback_reason}")

    summary_items = ", ".join(ci_reasons[:6])
    return AdmissionCheckResult(
        admitted=False,
        category="ci_prerequisites_missing",
        reasons=tuple(ci_reasons),
        detail=(
            f"CI onboarding bead {cand.issue_id} blocked for {target_repo}: {summary_items}. "
            f"Verify with `factory-ctl repo-init-check {target_repo} --json`."
        ),
        triage_verdict="manual_decision",
        snooze_seconds=snooze_s,
        target_machine=eff_machine,
        repo_path=eff_path,
    )


def check_bead_dependencies(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    raw_bead: Mapping[str, Any] | None = None,
    bead_detail_fn: Callable[[ProactiveCandidate], Mapping[str, Any] | None] | None = None,
    known_statuses: Mapping[str, str] | None = None,
    closed_issues: Mapping[str, str] | None = None,
) -> AdmissionCheckResult:
    """Defer `cand` when it has open blocking dependencies (fail-open on errors/unknowns)."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()

    detail = raw_bead
    if detail is None and bead_detail_fn is not None:
        try:
            probe = bead_detail_fn(cand)
        except Exception:
            probe = None
        if isinstance(probe, Mapping):
            detail = probe

    open_blockers = extract_open_blocking_dependencies(
        cand,
        raw_bead=detail,
        known_statuses=known_statuses,
        closed_issues=closed_issues,
    )
    if not open_blockers:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    shown = ", ".join(open_blockers[:5])
    return AdmissionCheckResult(
        admitted=False,
        category="blocked_by_dependency",
        reasons=tuple(f"open_blocking_dependency:{dep_id}" for dep_id in open_blockers[:5]),
        detail=f"Bead {cand.issue_id} is blocked by open dependency {shown}",
        triage_verdict="manual_decision",
        snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["blocked_by_dependency"] * 3600.0,
        blocking_dependencies=open_blockers,
        target_machine=eff_machine,
        repo_path=eff_path,
    )


def _kube_alert_root_cause_family(alertname: str) -> str:
    cleaned = (alertname or "").strip()
    for family, pattern in _KUBE_ALERT_FAMILY_PATTERNS:
        if pattern.search(cleaned):
            return family
    return cleaned.lower()


def _normalize_kube_alert_target(namespace: str, target: str) -> tuple[str, str] | None:
    ns_norm = (namespace or "").strip().lower()
    tgt_raw = (target or "").strip().strip("`'\"")
    if not tgt_raw or tgt_raw.lower() in _GENERIC_ALERT_TARGETS:
        return None
    m_v4 = _IPV4_PORT_RE.match(tgt_raw)
    if m_v4:
        ip = m_v4.group(1)
        return (ip, ip)
    m_v6 = _IPV6_PORT_RE.match(tgt_raw)
    if m_v6:
        ip6 = m_v6.group(1).lower()
        return (ip6, ip6)
    m_hp = _HOST_PORT_RE.match(tgt_raw)
    if m_hp:
        host = m_hp.group(1).lower()
        return (host, host)
    tgt_norm = tgt_raw.lower()
    if ns_norm and ns_norm != "cluster":
        combined = f"{ns_norm}/{tgt_norm}"
        return (combined, combined)
    return (tgt_norm, tgt_norm)


def parse_kube_alert_identity(
    title: str = "",
    *,
    description: str = "",
    labels: Sequence[str] = (),
    repo: str = "",
    repo_path: str = "",
    machine: str = "",
) -> dict[str, str] | None:
    """Parse Alertmanager identity from kube-lvl47 bead/alert metadata, or return `None`."""
    for lbl in labels or ():
        if str(lbl or "").strip().lower() in _NON_ALERTMANAGER_LABELS:
            return None

    canon_repo = canonical_repo_name(repo, repo_path, machine)
    title_s = title or ""
    desc_s = description or ""
    combined = f"{title_s}\n{desc_s}"

    fp_match = _KUBE_ALERT_FP_RE.search(combined)
    title_match = _KUBE_ALERT_TITLE_RE.search(title_s)

    if not fp_match and not title_match:
        return None

    if canon_repo and canon_repo != "kube-lvl47" and not fp_match:
        return None

    cluster = ""
    alertname = ""
    namespace = ""
    target = ""
    fingerprint = ""
    if fp_match:
        cluster = fp_match.group(1).strip().lower()
        alertname = fp_match.group(2).strip()
        namespace = fp_match.group(3).strip().lower()
        target = fp_match.group(4).strip().strip("`'\"")
        fingerprint = f"kube-alert:{cluster}:{alertname}:{namespace}:{target}"
    elif title_match:
        cluster = title_match.group(1).strip().lower()
        alertname = title_match.group(2).strip()
        raw_scope = title_match.group(3).strip().strip("`'\"")
        if "/" in raw_scope:
            ns_part, tgt_part = raw_scope.split("/", 1)
            namespace = ns_part.strip().lower()
            target = tgt_part.strip().strip("`'\"")
        else:
            namespace = ""
            target = raw_scope
        if any(ch.isspace() for ch in namespace) or any(ch.isspace() for ch in target):
            return None
        fingerprint = f"kube-alert:{cluster}:{alertname}:{namespace}:{target}"

    if not alertname or _NON_ALERTMANAGER_NAME_RE.search(alertname):
        return None

    norm = _normalize_kube_alert_target(namespace, target)
    if norm is None:
        return None
    target_norm, host_key = norm
    return {
        "cluster": cluster,
        "alertname": alertname,
        "namespace": namespace,
        "target": target_norm,
        "host_key": host_key,
        "root_cause_family": _kube_alert_root_cause_family(alertname),
        "fingerprint": fingerprint,
    }


def _kube_alert_match_kind(ident_a: Mapping[str, str], ident_b: Mapping[str, str]) -> str:
    if (
        ident_a["alertname"].lower() == ident_b["alertname"].lower()
        and ident_a["target"] == ident_b["target"]
    ):
        return "same_alert_same_target"
    if (
        ident_a["host_key"]
        and ident_a["host_key"] == ident_b["host_key"]
        and ident_a["root_cause_family"] == ident_b["root_cause_family"]
    ):
        return "same_host_root_cause_family"
    return ""


def _candidate_alert_rank(cand: ProactiveCandidate) -> tuple[int, float, str]:
    created_ts = parse_iso_timestamp(cand.created_at)
    return (
        int(cand.priority),
        created_ts if created_ts is not None else float("inf"),
        cand.issue_id,
    )


def check_duplicate_kube_alert(
    cand: ProactiveCandidate,
    *,
    all_candidates: Sequence[ProactiveCandidate] = (),
    active_lanes: Sequence[LaneRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    open_alerts: Sequence[Any] = (),
    spawned_candidates: Sequence[ProactiveCandidate] = (),
    closed_issues: Mapping[str, str] | None = None,
    now: float | None = None,
    target_machine: str = "",
) -> AdmissionCheckResult:
    """Defer `cand` when another active/higher-precedence Alertmanager issue covers the same host/root-cause."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()

    ident_a = parse_kube_alert_identity(
        cand.title,
        description=f"{cand.description}\n{cand.notes}" if cand.notes else cand.description,
        labels=cand.labels,
        repo=cand.repo,
        repo_path=cand.repo_path,
        machine=cand.machine,
    )
    if ident_a is None:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    ref_now = time.time() if now is None else float(now)
    snooze_s = DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["duplicate_kube_alert"] * 3600.0

    triage_by_issue: dict[str, ProactiveTriageRecord] = {}
    for rec in triage_records:
        if not rec.issue_id:
            continue
        prev = triage_by_issue.get(rec.issue_id)
        if prev is None or rec.triaged_at >= prev.triaged_at:
            triage_by_issue[rec.issue_id] = rec

    cand_by_id: dict[str, ProactiveCandidate] = {c.issue_id: c for c in all_candidates if c.issue_id}

    def _dup_result(peer_id: str, match_kind: str) -> AdmissionCheckResult:
        return AdmissionCheckResult(
            admitted=False,
            category="duplicate_kube_alert",
            reasons=(f"duplicate_kube_alert:{peer_id}:{match_kind}",),
            detail=(
                f"Bead {cand.issue_id} duplicates active Alertmanager issue {peer_id} "
                f"({match_kind}, {ident_a['host_key']}/{ident_a['root_cause_family']})"
            ),
            triage_verdict="manual_decision",
            snooze_seconds=snooze_s,
            duplicate_of=peer_id,
            target_machine=eff_machine,
            repo_path=eff_path,
        )

    for ln in active_lanes:
        if ln.status in TERMINAL_LANE_STATUSES or not ln.issue_id or ln.issue_id == cand.issue_id:
            continue
        ln_repo = canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine)
        peer_cand = cand_by_id.get(ln.issue_id)
        ident_b = parse_kube_alert_identity(
            peer_cand.title if peer_cand is not None else ln.title,
            description=(
                f"{peer_cand.description}\n{peer_cand.notes}"
                if (peer_cand is not None and peer_cand.notes)
                else (peer_cand.description if peer_cand is not None else "")
            ),
            labels=peer_cand.labels if peer_cand is not None else (),
            repo=ln_repo or (peer_cand.repo if peer_cand is not None else ""),
            repo_path=ln.repo_root,
            machine=ln.machine,
        )
        if ident_b is None:
            continue
        mk = _kube_alert_match_kind(ident_a, ident_b)
        if mk:
            return _dup_result(ln.issue_id, mk)

    for sp in spawned_candidates:
        if not sp.issue_id or sp.issue_id == cand.issue_id:
            continue
        ident_b = parse_kube_alert_identity(
            sp.title,
            description=f"{sp.description}\n{sp.notes}" if sp.notes else sp.description,
            labels=sp.labels,
            repo=sp.repo,
            repo_path=sp.repo_path,
            machine=sp.machine,
        )
        if ident_b is None:
            continue
        mk = _kube_alert_match_kind(ident_a, ident_b)
        if mk:
            return _dup_result(sp.issue_id, mk)

    rank_a = _candidate_alert_rank(cand)
    seen_peer_ids: set[str] = set()
    for peer in all_candidates:
        if not peer.issue_id or peer.issue_id == cand.issue_id:
            continue
        if peer.status.strip().lower() in TERMINAL_BEAD_STATUSES:
            continue
        peer_canon_repo = canonical_repo_name(peer.repo, peer.repo_path, peer.machine)
        peer_closed_ts = _closed_ts_for_issue(peer_canon_repo, peer.issue_id, closed_issues)
        if peer_closed_ts is not None and _candidate_superseded_by_closed(peer, peer_closed_ts):
            continue
        ident_b = parse_kube_alert_identity(
            peer.title,
            description=f"{peer.description}\n{peer.notes}" if peer.notes else peer.description,
            labels=peer.labels,
            repo=peer.repo,
            repo_path=peer.repo_path,
            machine=peer.machine,
        )
        if ident_b is None:
            continue
        mk = _kube_alert_match_kind(ident_a, ident_b)
        if not mk:
            continue
        seen_peer_ids.add(peer.issue_id)
        peer_triage = triage_by_issue.get(peer.issue_id)
        if (
            peer_triage is not None
            and peer_triage.verdict == "stale"
            and (peer_triage.snooze_until <= 0 or ref_now < peer_triage.snooze_until)
        ):
            continue
        peer_meta = (peer_triage.meta or {}) if peer_triage is not None else {}
        if (
            peer_triage is not None
            and peer_triage.verdict == "manual_decision"
            and (peer_triage.snooze_until <= 0 or ref_now < peer_triage.snooze_until)
            and str(peer_meta.get("duplicate_of_issue_id") or "") == cand.issue_id
        ):
            continue
        if peer.status.strip().lower() in ("in_progress", "blocked"):
            return _dup_result(peer.issue_id, mk)
        if (
            peer_triage is not None
            and peer_triage.verdict in ("manual_decision", "work", "easy_fix")
            and (peer_triage.snooze_until <= 0 or ref_now < peer_triage.snooze_until)
        ):
            return _dup_result(peer.issue_id, mk)
        if _candidate_alert_rank(peer) < rank_a:
            return _dup_result(peer.issue_id, mk)

    for issue_id, rec in triage_by_issue.items():
        if issue_id == cand.issue_id or issue_id in seen_peer_ids:
            continue
        if rec.verdict not in ("manual_decision", "work", "easy_fix"):
            continue
        if rec.snooze_until > 0 and ref_now >= rec.snooze_until:
            continue
        rec_canon_repo = canonical_repo_name(rec.repo, "", rec.machine)
        rec_closed_ts = _closed_ts_for_issue(rec_canon_repo, issue_id, closed_issues)
        if rec_closed_ts is not None:
            rec_upd_ts = parse_iso_timestamp(rec.bead_updated_at)
            cls_ts = parse_iso_timestamp(rec_closed_ts)
            if rec_upd_ts is None or cls_ts is None or cls_ts >= rec_upd_ts:
                continue
        rec_meta = rec.meta or {}
        if str(rec_meta.get("duplicate_of_issue_id") or "") == cand.issue_id:
            continue
        meta_title = str(rec_meta.get("title") or "")
        meta_fp = str(rec_meta.get("fingerprint") or "")
        ident_b = parse_kube_alert_identity(
            meta_title or rec.reason,
            description="\n".join(part for part in (meta_fp, rec.evidence, rec.reason) if part),
            repo=rec.repo,
            machine=rec.machine,
        )
        if ident_b is None:
            continue
        mk = _kube_alert_match_kind(ident_a, ident_b)
        if mk:
            return _dup_result(issue_id, mk)

    for alert in open_alerts:
        al_status = str(getattr(alert, "status", "") or "").strip().lower()
        if al_status and al_status != "open":
            continue
        al_source = str(getattr(alert, "source", "") or "").strip()
        if al_source in _PROTECTED_ALERT_SOURCES:
            continue
        al_title = str(getattr(alert, "title", "") or "")
        al_body = str(getattr(alert, "body", "") or "")
        al_repo = str(getattr(alert, "repo", "") or "")
        al_repo_path = str(getattr(alert, "repo_path", "") or "")
        al_machine = str(getattr(alert, "machine", "") or "")
        al_issue_id = str(getattr(alert, "issue_id", "") or "").strip()
        if not al_issue_id:
            refs, _ = extract_alert_bead_refs(al_body, title=al_title)
            if refs:
                al_issue_id = refs[0]
        if al_issue_id and al_issue_id == cand.issue_id:
            continue
        al_dedupe_key = canonical_dedupe_key(
            str(getattr(alert, "dedupe_key", "") or ""),
            repo=al_repo,
            issue_id=al_issue_id,
        )
        if al_dedupe_key and al_dedupe_key == cand.dedupe_key():
            continue
        ident_b = parse_kube_alert_identity(
            al_title,
            description=al_body,
            repo=al_repo,
            repo_path=al_repo_path,
            machine=al_machine,
        )
        if ident_b is None:
            continue
        mk = _kube_alert_match_kind(ident_a, ident_b)
        if mk:
            peer_label = al_issue_id or f"alert:{getattr(alert, 'alert_id', 'open')}"
            return _dup_result(peer_label, mk)

    return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)


def detect_manual_or_wrong_repo_markers(
    cand_or_title: ProactiveCandidate | str,
    *,
    description: str = "",
    notes: str = "",
    labels: Sequence[str] = (),
    current_repo: str = "",
) -> tuple[str, ...]:
    """Detect explicit physical-hardware, manual-only, external-Windows-host, umbrella, wrong-repo, or terminal-handoff markers."""
    if isinstance(cand_or_title, ProactiveCandidate):
        title = cand_or_title.title
        desc = "\n".join(p for p in (cand_or_title.description, description) if p)
        all_notes = "\n".join(p for p in (cand_or_title.notes, notes) if p)
        all_labels = tuple(cand_or_title.labels or ()) + tuple(labels or ())
        eff_repo = (
            current_repo
            or canonical_repo_name(
                cand_or_title.repo,
                cand_or_title.repo_path,
                cand_or_title.machine,
            )
        ).strip().lower()
    else:
        title = str(cand_or_title or "")
        desc = description or ""
        all_notes = notes or ""
        all_labels = tuple(labels or ())
        eff_repo = str(current_repo or "").strip().lower()

    found: list[str] = []
    seen: set[str] = set()

    for lbl in all_labels:
        mapped = _MANUAL_OR_WRONG_REPO_LABELS.get(str(lbl or "").strip().lower())
        if mapped and mapped not in seen:
            seen.add(mapped)
            found.append(mapped)

    text = "\n".join(part for part in (title, desc, all_notes) if part)
    if text:
        for marker, pattern in _MANUAL_OR_WRONG_REPO_TEXT_PATTERNS:
            if marker not in seen and pattern.search(text):
                seen.add(marker)
                found.append(marker)

    if all_notes:
        for marker, pattern in _TERMINAL_HANDOFF_NOTES_PATTERNS:
            if marker not in seen and pattern.search(all_notes):
                seen.add(marker)
                found.append(marker)
        if "wrong_repo" not in seen:
            for match in _MOVED_TO_REPO_RE.finditer(all_notes):
                raw_target = match.group(1).strip(".,;:)'\"`")
                target_lower = raw_target.lower()
                if not target_lower or target_lower in _MOVED_TO_NON_REPO_WORDS:
                    continue
                target_canon = canonical_repo_name(raw_target, "", "").strip().lower()
                if eff_repo and target_canon == eff_repo:
                    continue
                seen.add("wrong_repo")
                found.append("wrong_repo")
                break
    return tuple(found)


def check_deferred_until(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    extra_description: str = "",
    extra_notes: str = "",
    now: float | None = None,
) -> AdmissionCheckResult:
    """Defer `cand` when title/description/notes contain a strictly future UTC deferral date."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()

    text = "\n".join(
        part
        for part in (cand.title, cand.description, extra_description, cand.notes, extra_notes)
        if part
    )
    if not text:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    now_ts = time.time() if now is None else float(now)
    today_date = datetime.fromtimestamp(now_ts, tz=timezone.utc).date()

    best_dt: datetime | None = None
    best_date_str = ""
    for match in _DEFERRED_UNTIL_RE.finditer(text):
        date_str = match.group(1)
        try:
            target_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if target_dt.date() <= today_date:
            continue
        if best_dt is None or target_dt > best_dt:
            best_dt = target_dt
            best_date_str = date_str

    if best_dt is None:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    remaining = max(0.0, best_dt.timestamp() - now_ts)
    snooze_seconds = max(3600.0, min(remaining, 14.0 * 86400.0))
    return AdmissionCheckResult(
        admitted=False,
        category="deferred_until",
        reasons=(f"deferred_until:{best_date_str}",),
        detail=f"Bead {cand.issue_id} deferred until {best_date_str}",
        triage_verdict="manual_decision",
        snooze_seconds=snooze_seconds,
        target_machine=eff_machine,
        repo_path=eff_path,
    )


def check_manual_or_wrong_repo(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    extra_description: str = "",
    extra_notes: str = "",
    extra_labels: Sequence[str] = (),
) -> AdmissionCheckResult:
    """Defer `cand` to `manual_decision` when explicit non-automatable or wrong-repo markers are present."""
    parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
    eff_machine = (target_machine or cand.machine or parsed_machine).strip()
    eff_path = (raw_path or cand.repo_path or "").strip()

    markers = detect_manual_or_wrong_repo_markers(
        cand,
        description=extra_description,
        notes=extra_notes,
        labels=extra_labels,
    )
    if not markers:
        return AdmissionCheckResult(admitted=True, target_machine=eff_machine, repo_path=eff_path)

    marker_csv = ",".join(markers)
    return AdmissionCheckResult(
        admitted=False,
        category="manual_or_wrong_repo",
        reasons=tuple(f"manual_or_wrong_repo:{m}" for m in markers),
        detail=f"Bead {cand.issue_id} flagged as manual/wrong-repo ({marker_csv})",
        triage_verdict="manual_decision",
        snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["manual_or_wrong_repo"] * 3600.0,
        manual_markers=markers,
        target_machine=eff_machine,
        repo_path=eff_path,
    )


def run_pre_spawn_admission_preflight(
    cand: ProactiveCandidate,
    *,
    target_machine: str = "",
    cfg: ProactiveConfig | None = None,
    repo_catalog: Mapping[str, Any] | Sequence[str] | set[str] | frozenset[str] | None = None,
    local_issue_paths: Mapping[tuple[str, str], str] | None = None,
    worker_issue_paths: Mapping[str, Mapping[tuple[str, str], str]] | None = None,
    repo_readiness_fn: Callable[[ProactiveCandidate], AdmissionCheckResult | RepoCapability | Mapping[str, Any] | bool] | None = None,
    host_desktop_capabilities: Mapping[str, bool] | None = None,
    host_capabilities: HostCapabilities | None = None,
    bead_status_fn: Callable[[ProactiveCandidate], str | Mapping[str, Any] | tuple[str | None, str | None] | None] | None = None,
    bead_detail_fn: Callable[[ProactiveCandidate], Mapping[str, Any] | None] | None = None,
    all_candidates: Sequence[ProactiveCandidate] = (),
    active_lanes: Sequence[LaneRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    open_alerts: Sequence[Any] = (),
    closed_issues: Mapping[str, str] | None = None,
    prereq_status_fn: Callable[[str, str], str | Mapping[str, Any] | None] | None = None,
    ci_readiness_fn: Callable[[str], Mapping[str, Any]] | None = None,
    check_ci_readiness_live: bool = True,
    now: float | None = None,
    require_beads: bool = True,
    require_local_exists: bool = False,
    allow_remote_probe: bool = False,
    check_bead_freshness: bool = True,
    no_desktop_worker_online: bool = False,
) -> AdmissionCheckResult:
    """Run deterministic pre-spawn admission checks: repo, manual/dup, host hardware, single-probe bead snapshot."""
    repo_res = check_repo_readiness(
        cand,
        target_machine=target_machine,
        repo_catalog=repo_catalog,
        local_issue_paths=local_issue_paths,
        worker_issue_paths=worker_issue_paths,
        require_beads=require_beads,
        require_local_exists=require_local_exists,
        repo_readiness_fn=repo_readiness_fn,
    )
    if not repo_res.admitted:
        return repo_res

    manual_res = check_manual_or_wrong_repo(cand, target_machine=target_machine)
    if not manual_res.admitted:
        return manual_res

    defer_res = check_deferred_until(cand, target_machine=target_machine, now=now)
    if not defer_res.admitted:
        return defer_res

    has_dup_context = bool(all_candidates or active_lanes or triage_records or open_alerts)
    if has_dup_context:
        dup_res = check_duplicate_kube_alert(
            cand,
            all_candidates=all_candidates,
            active_lanes=active_lanes,
            triage_records=triage_records,
            open_alerts=open_alerts,
            closed_issues=closed_issues,
            now=now,
            target_machine=target_machine,
        )
        if not dup_res.admitted:
            return dup_res

    hw_res = check_host_hardware_capability(
        cand,
        target_machine=target_machine,
        host_desktop_capabilities=host_desktop_capabilities,
        cfg=cfg,
        host_capabilities=host_capabilities,
        no_desktop_worker_online=no_desktop_worker_online,
    )
    if not hw_res.admitted:
        return hw_res

    if check_bead_freshness:
        parsed_machine, raw_path = split_machine_key(cand.repo_path or "")
        eff_machine = (target_machine or cand.machine or parsed_machine).strip()
        eff_path = (raw_path or cand.repo_path or "").strip()
        canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)

        raw_bead: Mapping[str, Any] | None = None
        live_status: str | None = None
        if bead_detail_fn is not None:
            try:
                probe = bead_detail_fn(cand)
            except Exception:
                probe = None
            if isinstance(probe, Mapping):
                bead_obj = probe.get("bead") if isinstance(probe.get("bead"), Mapping) else probe
                raw_bead = bead_obj
                live_status = str(bead_obj.get("status") or "").strip().lower() or None
        elif bead_status_fn is not None:
            try:
                probe = bead_status_fn(cand)
            except Exception:
                probe = None
            if isinstance(probe, str):
                live_status = probe.strip().lower() or None
            elif isinstance(probe, tuple) and probe:
                live_status = str(probe[0] or "").strip().lower() or None
            elif isinstance(probe, Mapping):
                bead_obj = probe.get("bead") if isinstance(probe.get("bead"), Mapping) else probe
                raw_bead = bead_obj
                live_status = str(bead_obj.get("status") or "").strip().lower() or None
        elif not eff_machine:
            if eff_path:
                snap, _err = get_fresh_bead_snapshot(eff_path, cand.issue_id, timeout=8.0)
                if snap is not None:
                    raw_bead = snap
                    live_status = str(snap.get("status") or "").strip().lower() or None
        elif not allow_remote_probe:
            mirror_path = (local_issue_paths or {}).get((canon_repo, cand.issue_id), "")
            if mirror_path:
                snap, _err = get_fresh_bead_snapshot(mirror_path, cand.issue_id, timeout=8.0)
                if snap is not None:
                    raw_bead = snap
                    live_status = str(snap.get("status") or "").strip().lower() or None
        elif eff_path:
            try:
                remote_res = run_remote_factory_json(
                    eff_machine,
                    ["bead", "inspect", "--repo", eff_path, cand.issue_id, "--commits", "1"],
                    timeout_s=8.0,
                )
                if isinstance(remote_res, Mapping):
                    bead_obj = remote_res.get("bead")
                    if isinstance(bead_obj, Mapping):
                        raw_bead = bead_obj
                        live_status = str(bead_obj.get("status") or "").strip().lower() or None
            except Exception:
                raw_bead = None
                live_status = None

        if live_status:
            if live_status in TERMINAL_BEAD_STATUSES:
                return AdmissionCheckResult(
                    admitted=False,
                    category="bead_not_open",
                    reasons=(f"bead_already_resolved:{live_status}",),
                    detail=f"Bead {cand.issue_id} is already {live_status} on fresh check",
                    triage_verdict="stale",
                    snooze_seconds=DEFAULT_ADMISSION_DEFER_SNOOZE_HOURS["bead_not_open"] * 3600.0,
                    fresh_status=live_status,
                    target_machine=eff_machine,
                    repo_path=eff_path,
                )
            if live_status not in ACTIONABLE_BEAD_STATUSES:
                return AdmissionCheckResult(
                    admitted=False,
                    category="bead_not_open",
                    reasons=(f"bead_not_actionable:{live_status}",),
                    detail=f"Bead {cand.issue_id} is currently {live_status} (not open/ready)",
                    triage_verdict="",
                    snooze_seconds=0.0,
                    fresh_status=live_status,
                    target_machine=eff_machine,
                    repo_path=eff_path,
                )

        ci_prereq_res = check_ci_onboarding_prerequisites(
            cand,
            target_machine=target_machine,
            raw_bead=raw_bead,
            closed_issues=closed_issues,
            prereq_status_fn=prereq_status_fn,
            ci_readiness_fn=ci_readiness_fn,
            check_live_readiness=check_ci_readiness_live,
        )
        if not ci_prereq_res.admitted:
            return ci_prereq_res

        dep_res = check_bead_dependencies(
            cand,
            target_machine=target_machine,
            raw_bead=raw_bead,
            closed_issues=closed_issues,
        )
        if not dep_res.admitted:
            return dep_res

        if raw_bead is not None:
            extra_desc = str(raw_bead.get("description") or "")
            extra_notes = str(raw_bead.get("notes") or "")
            raw_labels = raw_bead.get("labels")
            extra_labels: tuple[str, ...] = (
                tuple(str(l).strip() for l in raw_labels if str(l or "").strip())
                if isinstance(raw_labels, (list, tuple))
                else ()
            )
            if extra_desc or extra_notes or extra_labels:
                enriched_manual = check_manual_or_wrong_repo(
                    cand,
                    target_machine=target_machine,
                    extra_description=extra_desc,
                    extra_notes=extra_notes,
                    extra_labels=extra_labels,
                )
                if not enriched_manual.admitted:
                    return enriched_manual
                enriched_defer = check_deferred_until(
                    cand,
                    target_machine=target_machine,
                    extra_description=extra_desc,
                    extra_notes=extra_notes,
                    now=now,
                )
                if not enriched_defer.admitted:
                    return enriched_defer
            if has_dup_context and (extra_desc or extra_notes or extra_labels):
                merged_labels = tuple(dict.fromkeys(tuple(cand.labels or ()) + extra_labels))
                enriched_cand = replace(
                    cand,
                    description="\n".join(p for p in (cand.description, extra_desc) if p),
                    notes="\n".join(p for p in (cand.notes, extra_notes) if p),
                    labels=merged_labels,
                )
                enriched_dup = check_duplicate_kube_alert(
                    enriched_cand,
                    all_candidates=all_candidates,
                    active_lanes=active_lanes,
                    triage_records=triage_records,
                    open_alerts=open_alerts,
                    closed_issues=closed_issues,
                    now=now,
                    target_machine=target_machine,
                )
                if not enriched_dup.admitted:
                    return enriched_dup

        return AdmissionCheckResult(
            admitted=True,
            fresh_status=live_status or "",
            hardware_requirements=hw_res.hardware_requirements,
            target_machine=hw_res.target_machine,
            repo_path=repo_res.repo_path,
        )

    ci_prereq_res = check_ci_onboarding_prerequisites(
        cand,
        target_machine=target_machine,
        closed_issues=closed_issues,
        prereq_status_fn=prereq_status_fn,
        ci_readiness_fn=ci_readiness_fn,
        check_live_readiness=check_ci_readiness_live,
    )
    if not ci_prereq_res.admitted:
        return ci_prereq_res

    if cand.blocked_by:
        dep_res = check_bead_dependencies(
            cand,
            target_machine=target_machine,
            closed_issues=closed_issues,
        )
        if not dep_res.admitted:
            return dep_res

    return AdmissionCheckResult(
        admitted=True,
        hardware_requirements=hw_res.hardware_requirements,
        target_machine=hw_res.target_machine,
        repo_path=repo_res.repo_path,
    )


def _admission_entry_dict(cand: ProactiveCandidate, res: AdmissionCheckResult, *, target_machine: str = "") -> dict[str, Any]:
    mach = (target_machine or res.target_machine or cand.machine or "").strip()
    return {
        "issue_id": cand.issue_id,
        "dedupe_key": cand.dedupe_key(),
        "repo": cand.repo,
        "repo_path": cand.repo_path,
        "machine": mach or "local",
        "bead_updated_at": cand.updated_at,
        "category": res.category,
        "reasons": list(res.reasons),
        "detail": res.detail,
        "triage_verdict": res.triage_verdict,
        "snooze_seconds": res.snooze_seconds,
        "fresh_status": res.fresh_status,
        "hardware_requirements": list(res.hardware_requirements),
        "blocking_dependencies": list(res.blocking_dependencies),
        "duplicate_of": res.duplicate_of,
        "manual_markers": list(res.manual_markers),
    }


def _record_admission_outcome(
    ledger: FactoryLedger,
    entry: Mapping[str, Any],
    *,
    event_kind: str,
    execution_mode: str,
    now: float,
) -> None:
    dkey = str(entry.get("dedupe_key") or "").strip()
    issue_id = str(entry.get("issue_id") or "").strip()
    repo = str(entry.get("repo") or "").strip()
    repo_path = str(entry.get("repo_path") or "").strip()
    machine = str(entry.get("machine") or "local").strip()
    category = str(entry.get("category") or "").strip()
    reasons = [str(r) for r in (entry.get("reasons") or ()) if str(r or "").strip()]
    detail = str(entry.get("detail") or ", ".join(reasons)).strip()
    verdict = str(entry.get("triage_verdict") or "").strip()
    fresh_status = str(entry.get("fresh_status") or "").strip()
    hw_reqs = [str(r) for r in (entry.get("hardware_requirements") or ()) if str(r or "").strip()]
    blocking_deps = [str(r) for r in (entry.get("blocking_dependencies") or ()) if str(r or "").strip()]
    duplicate_of = str(entry.get("duplicate_of") or "").strip()
    manual_markers = [str(r) for r in (entry.get("manual_markers") or ()) if str(r or "").strip()]
    snooze_s = float(entry.get("snooze_seconds") or 0.0)
    bead_updated_at = str(entry.get("bead_updated_at") or "").strip()

    ledger.record_event(
        event_kind,
        {
            "dedupe_key": dkey,
            "issue_id": issue_id,
            "repo": repo,
            "repo_path": repo_path,
            "machine": machine,
            "execution_mode": execution_mode,
            "category": category,
            "reasons": reasons,
            "detail": detail,
            "triage_verdict": verdict,
            "fresh_status": fresh_status,
            "hardware_requirements": hw_reqs,
            "blocking_dependencies": blocking_deps,
            "duplicate_of": duplicate_of,
            "manual_markers": manual_markers,
        },
    )

    if dkey and issue_id and verdict in VALID_TRIAGE_VERDICTS:
        meta: dict[str, Any] = {
            "auto_admission": True,
            "admission_category": category,
            "admission_reasons": reasons,
        }
        if fresh_status:
            meta["fresh_status"] = fresh_status
        if hw_reqs:
            meta["hardware_requirements"] = hw_reqs
        if blocking_deps:
            meta["blocking_dependency_ids"] = blocking_deps
        if duplicate_of:
            meta["duplicate_of_issue_id"] = duplicate_of
        if manual_markers:
            meta["manual_markers"] = manual_markers
        ledger.upsert_proactive_triage(
            dedupe_key=dkey,
            issue_id=issue_id,
            verdict=verdict,
            repo=repo,
            machine="" if machine == "local" else machine,
            reason=detail or ", ".join(reasons),
            evidence=f"admission:{category}:{','.join(reasons)}",
            bead_updated_at=bead_updated_at,
            snooze_until=(now + snooze_s) if snooze_s > 0 else 0.0,
            meta=meta,
            now=now,
        )

    if dkey and category == "bead_not_open" and verdict == "stale":
        reason_tag = f"bead_{fresh_status or 'resolved'}"
        ledger.resolve_proactive_proposals(
            dedupe_key=dkey,
            status="triaged",
            verdict="stale",
            reason=reason_tag,
            now=now,
        )
        ledger.resolve_alerts(
            dedupe_key=dkey,
            issue_id=issue_id,
            repo=repo,
            exclude_sources=tuple(sorted(_PROTECTED_ALERT_SOURCES)),
            resolved_by=reason_tag,
            now=now,
        )


def evaluate_proactive_tick(
    cfg: ProactiveConfig,
    *,
    candidates: Sequence[ProactiveCandidate],
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord] = (),
    recent_events: Sequence[EventRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    pending_proposals: Sequence[ProactiveProposalRecord] = (),
    now: float | None = None,
    now_hour: int | None = None,
    fleet_role: str = "standalone",
    online_workers: Sequence[str] = (),
    host_capabilities: HostCapabilities | None = None,
    repo_capability_fn: Callable[[ProactiveCandidate], RepoCapability | Mapping[str, Any] | bool] | None = None,
    local_issue_paths: Mapping[tuple[str, str], str] | None = None,
    worker_issue_paths: Mapping[str, Mapping[tuple[str, str], str]] | None = None,
    local_max_held_lanes: int | None = None,
    worker_max_held_lanes: Mapping[str, int | None] | None = None,
    repo_catalog: Mapping[str, Any] | Sequence[str] | set[str] | frozenset[str] | None = None,
    repo_readiness_fn: Callable[[ProactiveCandidate], AdmissionCheckResult | RepoCapability | Mapping[str, Any] | bool] | None = None,
    host_desktop_capabilities: Mapping[str, bool] | None = None,
    require_repo_exists: bool = False,
    worker_resources: Mapping[str, HostResources | Mapping[str, Any]] | None = None,
    local_resources: HostResources | Mapping[str, Any] | None = None,
    worker_repo_paths: Mapping[str, Mapping[str, str]] | None = None,
    open_alerts: Sequence[Any] = (),
    closed_issues: Mapping[str, str] | None = None,
    bead_detail_fn: Callable[[ProactiveCandidate], Mapping[str, Any] | None] | None = None,
    ci_readiness_fn: Callable[[str], Mapping[str, Any]] | None = None,
    prereq_status_fn: Callable[[str, str], str | Mapping[str, Any] | None] | None = None,
    active_dispatch_keys: Collection[str] = (),
) -> ProactiveTickPlan:
    """Pure policy evaluation selecting bounded auto-spawns and proposals."""
    ref_now = time.time() if now is None else float(now)
    workers_tuple = tuple(dict.fromkeys(str(w).strip() for w in online_workers if str(w or "").strip()))
    workers_set = set(workers_tuple)
    is_master = (fleet_role or "").strip().lower() == "master"

    if not cfg.enabled:
        return ProactiveTickPlan(skipped=True, skip_reason="disabled", online_workers=workers_tuple)
    if cfg.paused:
        return ProactiveTickPlan(skipped=True, skip_reason="paused", online_workers=workers_tuple)
    if is_in_quiet_hours(cfg.quiet_hours, now_hour=now_hour):
        return ProactiveTickPlan(skipped=True, skip_reason="quiet_hours", online_workers=workers_tuple)

    active_lanes_list = [ln for ln in lanes if ln.status not in TERMINAL_LANE_STATUSES]
    held_lanes_list = [ln for ln in active_lanes_list if ln.status == "HELD"]
    slot_lanes_list = [ln for ln in active_lanes_list if ln.status != "HELD"]
    active_count = len(slot_lanes_list)
    held_count = len(held_lanes_list)
    available_slots = max(0, cfg.max_auto_lanes - active_count)
    local_active_count = sum(1 for ln in slot_lanes_list if not (ln.machine or "").strip())
    local_held_count = sum(1 for ln in held_lanes_list if not (ln.machine or "").strip())
    worker_active_counts: dict[str, int] = {}
    for ln in slot_lanes_list:
        mach = (ln.machine or "").strip()
        if mach:
            worker_active_counts[mach] = worker_active_counts.get(mach, 0) + 1
    worker_held_counts: dict[str, int] = {}
    for ln in held_lanes_list:
        mach = (ln.machine or "").strip()
        if mach:
            worker_held_counts[mach] = worker_held_counts.get(mach, 0) + 1
    worker_spawned_counts: dict[str, int] = {}

    def _norm_held_cap(val: int | None) -> int | None:
        if val is None:
            return None
        return None if int(val) <= 0 else int(val)

    eff_local_held_cap = _norm_held_cap(cfg.max_held_lanes if cfg.max_held_lanes is not None else local_max_held_lanes)
    worker_held_caps = worker_max_held_lanes or {}

    host_capable: bool | None = host_capabilities.capable if host_capabilities is not None else None
    host_block_reasons: tuple[str, ...] = tuple(host_capabilities.reasons) if host_capabilities is not None else ()

    if not is_master:
        execution_mode = "standalone"
        allow_local_spawn = True
        allow_remote_spawn = True
        effective_slots = available_slots
    elif workers_tuple:
        execution_mode = "workers"
        allow_remote_spawn = True
        allow_local_spawn = cfg.master_spawn_policy == "always"
        effective_slots = available_slots
    else:
        allow_remote_spawn = False
        if cfg.master_spawn_policy == "never":
            execution_mode = "master_fallback_disabled"
            allow_local_spawn = False
            effective_slots = 0
        elif host_capabilities is not None and not host_capabilities.capable:
            execution_mode = "master_fallback_blocked"
            allow_local_spawn = False
            effective_slots = 0
        else:
            execution_mode = "master_fallback"
            allow_local_spawn = True
            master_slots = max(0, cfg.master_max_auto_lanes - local_active_count)
            effective_slots = min(available_slots, master_slots)

    active_issue_keys: set[tuple[str, str]] = set()
    active_issue_ids: set[str] = set()
    for ln in active_lanes_list:
        active_issue_keys.add((ln.machine or "", ln.issue_id))
        active_issue_ids.add(ln.issue_id)

    terminal_issue_keys: set[tuple[str, str, str]] = set()
    terminal_canon_keys: set[tuple[str, str]] = set()
    for ln in lanes:
        if ln.status in TERMINAL_LANE_STATUSES and ln.issue_id:
            ln_mach = (ln.machine or "").strip()
            ln_repo = canonical_repo_name(ln.repo_name, ln.repo_root, ln_mach)
            terminal_issue_keys.add((ln_mach, ln_repo, ln.issue_id))
            terminal_canon_keys.add((ln_repo, ln.issue_id))

    triage_by_key: dict[str, ProactiveTriageRecord] = {}
    for rec in triage_records:
        tkey = canonical_dedupe_key(rec.dedupe_key, repo=rec.repo, issue_id=rec.issue_id)
        if not tkey:
            continue
        prev = triage_by_key.get(tkey)
        if prev is None or rec.triaged_at >= prev.triaged_at:
            triage_by_key[tkey] = rec

    recent_proposed_keys: set[str] = set()
    recent_spawned_keys: set[str] = set()
    recent_failed_spawn_keys: set[str] = set()
    recent_admission_skipped_keys: set[str] = set()
    recent_release_alert_keys: set[str] = set()
    escalated_proposal_keys: set[str] = {
        canonical_dedupe_key(p.dedupe_key, repo=p.repo, issue_id=p.issue_id)
        for p in pending_proposals
        if p.status == "pending" and p.alert_id
    }
    for ev in recent_events:
        if ref_now - ev.created_at > cfg.cooldown_seconds:
            continue
        raw_key = str(ev.payload.get("dedupe_key") or "")
        key = canonical_dedupe_key(
            raw_key,
            repo=str(ev.payload.get("repo") or ""),
            issue_id=str(ev.payload.get("issue_id") or ev.payload.get("triage_issue_id") or ""),
        )
        if not key:
            continue
        if ev.kind == "proactive_proposal":
            recent_proposed_keys.add(key)
        elif ev.kind == "proactive_spawn":
            recent_spawned_keys.add(key)
        elif ev.kind == "proactive_spawn_failed":
            recent_failed_spawn_keys.add(key)
        elif ev.kind == "proactive_admission_skipped":
            if str(ev.payload.get("category") or "") not in (
                "desktop_hardware_required",
                "blocked_by_dependency",
                "duplicate_kube_alert",
            ):
                recent_admission_skipped_keys.add(key)
        elif ev.kind == "proactive_release_alert":
            recent_release_alert_keys.add(key)

    def _host_desktop_cap(mach: str) -> bool | None:
        return resolve_host_desktop_capability(
            mach,
            host_desktop_capabilities=host_desktop_capabilities,
            cfg=cfg,
            host_capabilities=host_capabilities,
        )

    prefer_remote = is_master and bool(workers_tuple) and cfg.master_spawn_policy != "always"
    remote_worker_copy: dict[tuple[str, str], ProactiveCandidate] = {}
    if prefer_remote:
        for raw_cand in candidates:
            mach = (raw_cand.machine or "").strip()
            if not mach or mach not in workers_set:
                continue
            if raw_cand.status.strip().lower() not in ("open", "ready"):
                continue
            rkey = (canonical_repo_name(raw_cand.repo, raw_cand.repo_path, mach), raw_cand.issue_id)
            prev_rc = remote_worker_copy.get(rkey)
            if prev_rc is None:
                remote_worker_copy[rkey] = raw_cand
            else:
                needs_hw = bool(cfg.preflight_admission and detect_desktop_hardware_requirements(raw_cand))
                if needs_hw:
                    new_cap = _host_desktop_cap(mach)
                    old_cap = _host_desktop_cap((prev_rc.machine or "").strip())
                    new_rank = 2 if new_cap is True else (1 if new_cap is None else 0)
                    old_rank = 2 if old_cap is True else (1 if old_cap is None else 0)
                    if new_rank > old_rank:
                        remote_worker_copy[rkey] = raw_cand
                        continue
                    if new_rank < old_rank:
                        continue
                if cfg.preferred_worker and mach == cfg.preferred_worker and prev_rc.machine != cfg.preferred_worker:
                    remote_worker_copy[rkey] = raw_cand

    deduped_candidates = dedupe_proactive_candidates(
        candidates,
        closed_issues=closed_issues,
        preferred_worker=cfg.preferred_worker,
        prefer_remote=prefer_remote,
    )
    known_statuses: dict[str, str] = {}
    auth_by_key: dict[tuple[str, str], ProactiveCandidate] = {}
    for raw_c in candidates:
        if not raw_c.issue_id:
            continue
        raw_c_repo = canonical_repo_name(raw_c.repo, raw_c.repo_path, raw_c.machine)
        ck = (raw_c_repo, raw_c.issue_id)
        prev_c = auth_by_key.get(ck)
        if prev_c is None:
            auth_by_key[ck] = raw_c
        else:
            auth_by_key[ck] = choose_authoritative_record(
                prev_c,
                raw_c,
                preferred_machine=cfg.preferred_worker,
                prefer_epic=True,
                prefer_remote=prefer_remote,
            )
    for (raw_c_repo, raw_c_id), winner_c in auth_by_key.items():
        winner_status = winner_c.status.strip().lower()
        if winner_status:
            known_statuses[f"{raw_c_repo}:{raw_c_id}"] = winner_status
    eligible: list[ProactiveCandidate] = []
    seen_keys: set[str] = set()
    for cand in deduped_candidates:
        status_l = cand.status.strip().lower()
        if status_l not in ("open", "ready"):
            continue
        if is_epic_issue(issue_type=cand.issue_type, title=cand.title, labels=cand.labels):
            continue
        if (cand.machine or "", cand.issue_id) in active_issue_keys or cand.issue_id in active_issue_ids:
            continue
        if prefer_remote and not (cand.machine or "").strip():
            rkey = (canonical_repo_name(cand.repo, cand.repo_path, ""), cand.issue_id)
            worker_cand = remote_worker_copy.get(rkey)
            if worker_cand is not None:
                cand = replace(
                    cand,
                    machine=worker_cand.machine,
                    repo=worker_cand.repo,
                    repo_path=worker_cand.repo_path,
                )
        cand_mach = (cand.machine or "").strip()
        cand_repo = canonical_repo_name(cand.repo, cand.repo_path, cand_mach)
        if (cand_mach, cand_repo, cand.issue_id) in terminal_issue_keys:
            continue
        dkey = cand.dedupe_key()
        if dkey in seen_keys:
            continue
        if active_dispatch_keys and (dkey in active_dispatch_keys or cand.issue_id in active_dispatch_keys):
            continue
        triage = triage_by_key.get(dkey)
        if (
            triage is not None
            and triage.verdict == "stale"
            and _triage_is_current(triage, cand)
            and (triage.snooze_until <= 0 or ref_now < triage.snooze_until)
        ):
            continue
        seen_keys.add(dkey)
        eligible.append(cand)

    eligible.sort(key=lambda c: candidate_sort_key(c, cfg))

    spawn_actions: list[ProactiveCandidate] = []
    spawned_keys: set[str] = set()
    skipped_incapable: list[dict[str, Any]] = []
    freshness_warnings: list[dict[str, Any]] = []
    seen_freshness_repos: set[str] = set()
    admission_deferred: list[dict[str, Any]] = []
    admission_deferred_keys: set[str] = set()
    routing_decisions: list[dict[str, Any]] = []
    verified_easy_fix_keys: set[str] = set()
    verified_work_keys: set[str] = set()
    for cand in eligible:
        dkey = cand.dedupe_key()
        triage = triage_by_key.get(dkey)
        if (
            triage is not None
            and triage.verdict == "easy_fix"
            and _triage_is_current(triage, cand)
            and (triage.snooze_until <= 0 or ref_now < triage.snooze_until)
        ):
            verified_easy_fix_keys.add(dkey)
        elif (
            cfg.auto_spawn_work
            and triage is not None
            and triage.verdict == "work"
            and _triage_is_current(triage, cand)
            and cand.priority <= cfg.auto_spawn_work_max_priority
        ):
            verified_work_keys.add(dkey)

    local_spawned_count = 0
    spawned_norm_titles: set[tuple[str, str]] = set()
    ordered_workers: tuple[str, ...] = tuple(
        dict.fromkeys(
            w
            for w in ((cfg.preferred_worker,) + workers_tuple if cfg.preferred_worker else workers_tuple)
            if w and w in workers_set
        )
    )
    local_issue_map = local_issue_paths or {}
    worker_issue_map = worker_issue_paths or {}
    worker_repo_map = worker_repo_paths or {}
    local_res_obj = coerce_host_resources(local_resources) or host_resources_from_capabilities(host_capabilities)
    worker_res_map = {
        k: res
        for k, v in (worker_resources or {}).items()
        if (res := coerce_host_resources(v)) is not None
    }

    def _resolve_worker_repo_path(w_mach: str, c_repo: str, c_issue_id: str) -> str:
        w_issues = worker_issue_map.get(w_mach) or {}
        direct = w_issues.get((c_repo, c_issue_id))
        if direct:
            return direct
        repo_direct = (worker_repo_map.get(w_mach) or {}).get(c_repo)
        if repo_direct:
            return repo_direct
        for (r_name, _iid), r_path in w_issues.items():
            if r_name == c_repo and r_path:
                return r_path
        return ""

    def _worker_has_slot(mach: str, *, work_pass: bool = False) -> bool:
        if is_master and mach not in workers_set:
            return False
        w_held_raw = worker_held_caps.get(mach) if mach in worker_held_caps else cfg.max_held_lanes
        w_held_cap = _norm_held_cap(w_held_raw)
        if w_held_cap is not None and worker_held_counts.get(mach, 0) >= w_held_cap:
            return False
        cap = effective_worker_work_lanes(cfg, mach) if work_pass else effective_worker_auto_lanes(cfg, mach)
        if cap is None:
            return True
        return worker_active_counts.get(mach, 0) + worker_spawned_counts.get(mach, 0) < cap

    def _master_candidate_eligible(
        local_cand: ProactiveCandidate,
        *,
        record_skip: bool,
        work_pass: bool = False,
    ) -> bool:
        if not allow_local_spawn:
            return False
        if eff_local_held_cap is not None and local_held_count >= eff_local_held_cap:
            if record_skip:
                skipped_incapable.append(
                    {
                        "issue_id": local_cand.issue_id,
                        "repo": local_cand.repo,
                        "repo_path": local_cand.repo_path,
                        "reasons": [f"held_lanes_cap_reached({local_held_count}/{eff_local_held_cap})"],
                    }
                )
            return False
        m_cap = effective_master_work_lanes(cfg) if work_pass else cfg.master_max_auto_lanes
        if local_active_count + local_spawned_count >= m_cap:
            return False
        if not is_repo_autospawn_enabled(
            cfg,
            local_cand.repo,
            repo_path=local_cand.repo_path,
            machine=local_cand.machine,
            for_master_local=True,
        ):
            return False
        if host_capabilities is not None and not host_capabilities.capable:
            if record_skip:
                skipped_incapable.append(
                    {
                        "issue_id": local_cand.issue_id,
                        "repo": local_cand.repo,
                        "repo_path": local_cand.repo_path,
                        "reasons": list(host_capabilities.reasons),
                    }
                )
            return False
        if repo_capability_fn is not None:
            raw_cap = repo_capability_fn(local_cand)
            cap_fresh = _extract_capability_freshness(raw_cap)
            if cap_fresh is not None:
                f_status = str(cap_fresh.get("status") or "")
                f_behind = cap_fresh.get("behind_count")
                f_dirty = bool(cap_fresh.get("dirty"))
                if f_status in ("behind", "offline", "error") or (isinstance(f_behind, int) and f_behind > 0) or f_dirty:
                    fkey = str(cap_fresh.get("repo_path") or local_cand.repo_path or local_cand.repo)
                    if fkey not in seen_freshness_repos:
                        seen_freshness_repos.add(fkey)
                        freshness_warnings.append(
                            {
                                "repo": str(cap_fresh.get("repo_name") or local_cand.repo),
                                "repo_path": str(cap_fresh.get("repo_path") or local_cand.repo_path),
                                "default_branch": str(cap_fresh.get("default_branch") or ""),
                                "status": f_status,
                                "behind_count": f_behind,
                                "dirty": f_dirty,
                                "fetch_error": str(cap_fresh.get("fetch_error") or ""),
                            }
                        )
            cap_ok, cap_reasons = _extract_capability_verdict(raw_cap)
            if not cap_ok:
                if record_skip:
                    skipped_incapable.append(
                        {
                            "issue_id": local_cand.issue_id,
                            "repo": local_cand.repo,
                            "repo_path": local_cand.repo_path,
                            "reasons": list(cap_reasons or ("repo_incapable",)),
                        }
                    )
                return False
        return True

    def _worker_list_for_hw(hw_reqs: tuple[str, ...]) -> tuple[str, ...]:
        if not hw_reqs or not cfg.preflight_admission:
            return ordered_workers
        desktop_w: list[str] = []
        unknown_w: list[str] = []
        for w in ordered_workers:
            wcap = _host_desktop_cap(w)
            if wcap is True:
                desktop_w.append(w)
            elif wcap is None and cfg.unknown_desktop_host_policy == "allow":
                unknown_w.append(w)
        return tuple(desktop_w + unknown_w)

    def _has_any_desktop_host_available() -> bool:
        if any(_host_desktop_cap(w) is True for w in ordered_workers):
            return True
        if allow_local_spawn and _host_desktop_cap("") is True:
            return True
        return False

    def _record_admission_defer(
        target_cand: ProactiveCandidate,
        adm_res: AdmissionCheckResult,
        *,
        target_machine: str = "",
        dkey: str = "",
    ) -> None:
        entry = _admission_entry_dict(target_cand, adm_res, target_machine=target_machine)
        admission_deferred.append(entry)
        skipped_incapable.append(
            {
                "issue_id": target_cand.issue_id,
                "repo": target_cand.repo,
                "repo_path": target_cand.repo_path,
                "reasons": list(adm_res.reasons),
            }
        )
        if dkey:
            admission_deferred_keys.add(dkey)

    if effective_slots > 0 and cfg.mode in ("propose_and_labeled", "auto_spawn"):
        spawn_passes = (False, True) if (cfg.auto_spawn_work and verified_work_keys) else (False,)
        for work_pass in spawn_passes:
            for cand in eligible:
                if len(spawn_actions) >= effective_slots:
                    break
                dkey = cand.dedupe_key()
                if (
                    dkey in spawned_keys
                    or dkey in recent_spawned_keys
                    or dkey in recent_failed_spawn_keys
                    or dkey in recent_admission_skipped_keys
                    or dkey in admission_deferred_keys
                ):
                    continue
                cand_is_local = not (cand.machine or "").strip()
                has_label = cfg.auto_spawn_label in cand.labels
                is_verified_easy_fix = dkey in verified_easy_fix_keys
                is_verified_work = dkey in verified_work_keys
                triage = triage_by_key.get(dkey)
                if (
                    triage is not None
                    and triage.verdict == "manual_decision"
                    and _triage_is_current(triage, cand)
                    and (triage.snooze_until <= 0 or ref_now < triage.snooze_until)
                ):
                    t_meta = triage.meta or {}
                    t_cat = str(t_meta.get("admission_category") or "")
                    is_auto_adm = cfg.preflight_admission and bool(t_meta.get("auto_admission"))
                    can_unpark_desktop = (
                        is_auto_adm
                        and t_cat == "desktop_hardware_required"
                        and _has_any_desktop_host_available()
                    )
                    dep_ids = tuple(
                        str(x).strip()
                        for x in (t_meta.get("blocking_dependency_ids") or ())
                        if str(x or "").strip()
                    )
                    t_canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
                    can_unpark_dep = (
                        is_auto_adm
                        and t_cat == "blocked_by_dependency"
                        and bool(dep_ids)
                        and closed_issues is not None
                        and all(_is_issue_closed_in_map(t_canon_repo, dep_id, closed_issues) for dep_id in dep_ids)
                    )
                    can_unpark_ci_prereqs = (
                        is_auto_adm
                        and t_cat == "ci_prerequisites_missing"
                        and bool(dep_ids)
                        and closed_issues is not None
                        and all(_is_issue_closed_in_map(t_canon_repo, dep_id, closed_issues) for dep_id in dep_ids)
                    )
                    dup_id = str(t_meta.get("duplicate_of_issue_id") or "").strip()
                    can_unpark_dup = (
                        is_auto_adm
                        and t_cat == "duplicate_kube_alert"
                        and bool(dup_id)
                        and closed_issues is not None
                        and _is_issue_closed_in_map(t_canon_repo, dup_id, closed_issues)
                    )
                    if not (can_unpark_desktop or can_unpark_dep or can_unpark_ci_prereqs or can_unpark_dup):
                        continue
                if cfg.mode == "propose_and_labeled":
                    if work_pass:
                        if not is_verified_work:
                            continue
                    elif not (has_label or is_verified_easy_fix):
                        continue
                elif cfg.mode == "auto_spawn":
                    if work_pass:
                        continue

                canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
                norm_t = normalize_issue_title_key(cand.title)
                if norm_t and (canon_repo, norm_t) in spawned_norm_titles:
                    continue
                if cfg.preflight_admission:
                    ci_prereq_res = check_ci_onboarding_prerequisites(
                        cand,
                        target_machine=cand.machine,
                        known_statuses=known_statuses,
                        closed_issues=closed_issues,
                        prereq_status_fn=prereq_status_fn,
                        ci_readiness_fn=ci_readiness_fn,
                        check_live_readiness=ci_readiness_fn is not None,
                    )
                    if not ci_prereq_res.admitted:
                        if not work_pass:
                            _record_admission_defer(cand, ci_prereq_res, target_machine=cand.machine, dkey=dkey)
                        continue
                    dep_res = check_bead_dependencies(
                        cand,
                        target_machine=cand.machine,
                        bead_detail_fn=bead_detail_fn,
                        known_statuses=known_statuses,
                        closed_issues=closed_issues,
                    )
                    if not dep_res.admitted:
                        if not work_pass:
                            _record_admission_defer(cand, dep_res, target_machine=cand.machine, dkey=dkey)
                        continue
                    manual_res = check_manual_or_wrong_repo(cand, target_machine=cand.machine)
                    if not manual_res.admitted:
                        if not work_pass:
                            _record_admission_defer(cand, manual_res, target_machine=cand.machine, dkey=dkey)
                        continue
                    dup_res = check_duplicate_kube_alert(
                        cand,
                        all_candidates=deduped_candidates,
                        active_lanes=active_lanes_list,
                        triage_records=triage_records,
                        open_alerts=open_alerts,
                        spawned_candidates=spawn_actions,
                        closed_issues=closed_issues,
                        now=ref_now,
                        target_machine=cand.machine,
                    )
                    if not dup_res.admitted:
                        if not work_pass:
                            _record_admission_defer(cand, dup_res, target_machine=cand.machine, dkey=dkey)
                        continue
                canon_issue_key = (canon_repo, cand.issue_id)
                hw_reqs = detect_desktop_hardware_requirements(cand) if cfg.preflight_admission else ()
                eligible_workers = _worker_list_for_hw(hw_reqs)
                has_online_desktop_worker = any(_host_desktop_cap(w) is True for w in ordered_workers)
                heavy_req = (
                    detect_heavy_build_requirements(cand, build_node_rules=cfg.build_node_rules)
                    if cfg.heavy_build_routing
                    else None
                )
                heavy_ranked_workers: tuple[str, ...] = ()
                heavy_decision_meta: dict[str, Any] | None = None

                routed_cand = cand
                routed_local = cand_is_local

                if heavy_req is not None:
                    heavy_ranked_workers = rank_workers_for_heavy_build(
                        eligible_workers,
                        heavy_req=heavy_req,
                        worker_resources=worker_res_map,
                        preferred_worker=cfg.preferred_worker,
                    )
                    if is_master and allow_remote_spawn and heavy_ranked_workers and canon_issue_key not in terminal_canon_keys:
                        cand_mach_now = (cand.machine or "").strip()
                        cand_w_res = worker_res_map.get(cand_mach_now) if cand_mach_now else None
                        cand_w_docker_ok = not (
                            heavy_req.require_docker
                            and cand_w_res is not None
                            and cand_w_res.docker_daemon_ok is False
                        )
                        cand_w_rpath = (
                            _resolve_worker_repo_path(cand_mach_now, canon_repo, cand.issue_id)
                            if cand_mach_now
                            else ""
                        )
                        cand_w_eligible = (
                            bool(cand_mach_now)
                            and cand_mach_now in heavy_ranked_workers
                            and cand_w_docker_ok
                            and _worker_has_slot(cand_mach_now, work_pass=work_pass)
                            and bool(cand_w_rpath)
                            and is_repo_autospawn_enabled(
                                cfg,
                                f"{cand_mach_now}/{canon_repo}",
                                repo_path=cand_w_rpath,
                                machine=cand_mach_now,
                                for_master_local=False,
                            )
                        )
                        m_cap_now = effective_master_work_lanes(cfg) if work_pass else cfg.master_max_auto_lanes
                        local_master_fallback_allowed = (
                            allow_local_spawn
                            and heavy_req.fallback_to_master
                            and bool(local_issue_map.get(canon_issue_key))
                            and local_active_count + local_spawned_count < m_cap_now
                            and (local_res_obj is None or local_res_obj.docker_daemon_ok is not False)
                        )
                        chosen_heavy_worker = ""
                        chosen_heavy_rpath = ""
                        for w_mach in heavy_ranked_workers:
                            w_res = worker_res_map.get(w_mach)
                            if (
                                heavy_req.require_docker
                                and w_res is not None
                                and w_res.docker_daemon_ok is False
                            ):
                                continue
                            if not _worker_has_slot(w_mach, work_pass=work_pass):
                                continue
                            w_rpath = _resolve_worker_repo_path(w_mach, canon_repo, cand.issue_id)
                            if not w_rpath:
                                continue
                            if cand_is_local:
                                if not worker_beats_local_for_heavy_build(
                                    w_mach,
                                    heavy_req=heavy_req,
                                    worker_res=w_res,
                                    local_res=local_res_obj,
                                ):
                                    continue
                            elif w_mach != cand_mach_now:
                                if cand_w_eligible:
                                    cand_idx = heavy_ranked_workers.index(cand_mach_now)
                                    if heavy_ranked_workers.index(w_mach) >= cand_idx:
                                        continue
                                elif local_master_fallback_allowed:
                                    if not worker_beats_local_for_heavy_build(
                                        w_mach,
                                        heavy_req=heavy_req,
                                        worker_res=w_res,
                                        local_res=local_res_obj,
                                    ):
                                        continue
                            remote_try = replace(cand, machine=w_mach, repo=f"{w_mach}/{canon_repo}", repo_path=w_rpath)
                            if not is_repo_autospawn_enabled(
                                cfg,
                                remote_try.repo,
                                repo_path=remote_try.repo_path,
                                machine=remote_try.machine,
                                for_master_local=False,
                            ):
                                continue
                            chosen_heavy_worker = w_mach
                            chosen_heavy_rpath = w_rpath
                            break
                        if chosen_heavy_worker:
                            routed_cand = replace(
                                cand,
                                machine=chosen_heavy_worker,
                                repo=f"{chosen_heavy_worker}/{canon_repo}",
                                repo_path=chosen_heavy_rpath,
                            )
                            routed_local = False
                            heavy_decision_meta = {
                                "dedupe_key": dkey,
                                "issue_id": cand.issue_id,
                                "repo": canon_repo,
                                "profile": heavy_req.profile,
                                "rule_name": heavy_req.rule_name,
                                "target_host": chosen_heavy_worker,
                                "routed_by": "proactive_heavy_build",
                                "fallback_used": False,
                                "fallback_reason": "",
                                "ranked_workers": list(heavy_ranked_workers),
                            }
                        elif cand_is_local and not heavy_req.fallback_to_master:
                            if not work_pass:
                                skipped_incapable.append(
                                    {
                                        "issue_id": cand.issue_id,
                                        "repo": cand.repo,
                                        "repo_path": cand.repo_path,
                                        "reasons": ["heavy_build_worker_unavailable"],
                                    }
                                )
                            continue
                        elif cand_is_local:
                            heavy_decision_meta = {
                                "dedupe_key": dkey,
                                "issue_id": cand.issue_id,
                                "repo": canon_repo,
                                "profile": heavy_req.profile,
                                "rule_name": heavy_req.rule_name,
                                "target_host": "local",
                                "routed_by": "proactive_heavy_build",
                                "fallback_used": True,
                                "fallback_reason": "no_eligible_high_cpu_worker_available",
                                "ranked_workers": list(heavy_ranked_workers),
                            }
                        elif (
                            heavy_req.require_docker
                            and worker_res_map.get(cand_mach_now) is not None
                            and worker_res_map[cand_mach_now].docker_daemon_ok is False
                        ):
                            local_rpath = local_issue_map.get(canon_issue_key)
                            if (
                                allow_local_spawn
                                and heavy_req.fallback_to_master
                                and local_rpath
                                and (local_res_obj is None or local_res_obj.docker_daemon_ok is not False)
                            ):
                                routed_cand = replace(cand, machine="", repo=canon_repo, repo_path=local_rpath)
                                routed_local = True
                                heavy_decision_meta = {
                                    "dedupe_key": dkey,
                                    "issue_id": cand.issue_id,
                                    "repo": canon_repo,
                                    "profile": heavy_req.profile,
                                    "rule_name": heavy_req.rule_name,
                                    "target_host": "local",
                                    "routed_by": "proactive_heavy_build",
                                    "fallback_used": True,
                                    "fallback_reason": "candidate_worker_missing_docker",
                                    "ranked_workers": list(heavy_ranked_workers),
                                }
                            else:
                                if not work_pass:
                                    skipped_incapable.append(
                                        {
                                            "issue_id": cand.issue_id,
                                            "repo": cand.repo,
                                            "repo_path": cand.repo_path,
                                            "reasons": ["heavy_build_worker_missing_docker"],
                                        }
                                    )
                                continue
                    elif is_master and cand_is_local and not heavy_req.fallback_to_master:
                        if not work_pass:
                            skipped_incapable.append(
                                {
                                    "issue_id": cand.issue_id,
                                    "repo": cand.repo,
                                    "repo_path": cand.repo_path,
                                    "reasons": ["heavy_build_worker_unavailable"],
                                }
                            )
                        continue
                    elif is_master and cand_is_local:
                        heavy_decision_meta = {
                            "dedupe_key": dkey,
                            "issue_id": cand.issue_id,
                            "repo": canon_repo,
                            "profile": heavy_req.profile,
                            "rule_name": heavy_req.rule_name,
                            "target_host": "local",
                            "routed_by": "proactive_heavy_build",
                            "fallback_used": True,
                            "fallback_reason": "no_eligible_high_cpu_worker_available",
                            "ranked_workers": list(heavy_ranked_workers),
                        }
                elif is_master and cand_is_local and allow_remote_spawn and eligible_workers and worker_issue_map:
                    if canon_issue_key not in terminal_canon_keys:
                        for w_mach in eligible_workers:
                            if not _worker_has_slot(w_mach, work_pass=work_pass):
                                continue
                            w_rpath = (worker_issue_map.get(w_mach) or {}).get(canon_issue_key)
                            if not w_rpath:
                                continue
                            remote_try = replace(cand, machine=w_mach, repo=f"{w_mach}/{canon_repo}", repo_path=w_rpath)
                            if not is_repo_autospawn_enabled(
                                cfg,
                                remote_try.repo,
                                repo_path=remote_try.repo_path,
                                machine=remote_try.machine,
                                for_master_local=False,
                            ):
                                continue
                            routed_cand = remote_try
                            routed_local = False
                            break
                elif (
                    cfg.preflight_admission
                    and hw_reqs
                    and not cand_is_local
                    and _host_desktop_cap((cand.machine or "").strip()) is False
                ):
                    rerouted = False
                    if allow_remote_spawn and eligible_workers and worker_issue_map and canon_issue_key not in terminal_canon_keys:
                        for w_mach in eligible_workers:
                            if not _worker_has_slot(w_mach, work_pass=work_pass):
                                continue
                            w_rpath = (worker_issue_map.get(w_mach) or {}).get(canon_issue_key)
                            if not w_rpath:
                                continue
                            remote_try = replace(cand, machine=w_mach, repo=f"{w_mach}/{canon_repo}", repo_path=w_rpath)
                            if not is_repo_autospawn_enabled(
                                cfg,
                                remote_try.repo,
                                repo_path=remote_try.repo_path,
                                machine=remote_try.machine,
                                for_master_local=False,
                            ):
                                continue
                            routed_cand = remote_try
                            routed_local = False
                            rerouted = True
                            break
                    if (
                        not rerouted
                        and is_master
                        and allow_local_spawn
                        and _host_desktop_cap("") is True
                        and canon_issue_key not in terminal_canon_keys
                    ):
                        local_rpath = local_issue_map.get(canon_issue_key)
                        if local_rpath:
                            routed_cand = replace(cand, machine="", repo=canon_repo, repo_path=local_rpath)
                            routed_local = True

                if routed_local:
                    if not allow_local_spawn:
                        if not work_pass and is_master and workers_tuple:
                            skipped_incapable.append(
                                {
                                    "issue_id": routed_cand.issue_id,
                                    "repo": routed_cand.repo,
                                    "repo_path": routed_cand.repo_path,
                                    "reasons": ["waiting_for_worker"],
                                }
                            )
                        continue
                    if is_master:
                        if not _master_candidate_eligible(routed_cand, record_skip=not work_pass, work_pass=work_pass):
                            m_cap = effective_master_work_lanes(cfg) if work_pass else cfg.master_max_auto_lanes
                            if not allow_remote_spawn and local_active_count + local_spawned_count >= m_cap:
                                break
                            continue
                    else:
                        if eff_local_held_cap is not None and local_held_count >= eff_local_held_cap:
                            if not work_pass:
                                skipped_incapable.append(
                                    {
                                        "issue_id": routed_cand.issue_id,
                                        "repo": routed_cand.repo,
                                        "repo_path": routed_cand.repo_path,
                                        "reasons": [f"held_lanes_cap_reached({local_held_count}/{eff_local_held_cap})"],
                                    }
                                )
                            continue
                        if work_pass and cfg.master_max_work_lanes is not None:
                            if local_active_count + local_spawned_count >= max(0, int(cfg.master_max_work_lanes)):
                                continue
                        if not is_repo_autospawn_enabled(
                            cfg,
                            routed_cand.repo,
                            repo_path=routed_cand.repo_path,
                            machine=routed_cand.machine,
                            for_master_local=False,
                        ):
                            continue
                        if repo_capability_fn is not None:
                            cap_ok, cap_reasons = _extract_capability_verdict(repo_capability_fn(routed_cand))
                            if not cap_ok:
                                if not work_pass:
                                    skipped_incapable.append(
                                        {
                                            "issue_id": routed_cand.issue_id,
                                            "repo": routed_cand.repo,
                                            "repo_path": routed_cand.repo_path,
                                            "reasons": list(cap_reasons or ("repo_incapable",)),
                                        }
                                    )
                                continue
                    if cfg.preflight_admission:
                        hw_res = check_host_hardware_capability(
                            routed_cand,
                            target_machine="",
                            host_desktop_capabilities=host_desktop_capabilities,
                            cfg=cfg,
                            host_capabilities=host_capabilities,
                            no_desktop_worker_online=is_master and not has_online_desktop_worker,
                        )
                        if not hw_res.admitted:
                            if not work_pass:
                                _record_admission_defer(routed_cand, hw_res, target_machine="", dkey=dkey)
                            continue
                        repo_res = check_repo_readiness(
                            routed_cand,
                            target_machine="",
                            repo_catalog=repo_catalog,
                            local_issue_paths=local_issue_paths if repo_catalog is not None else None,
                            require_beads=True,
                            require_local_exists=require_repo_exists,
                            repo_readiness_fn=repo_readiness_fn,
                        )
                        if not repo_res.admitted:
                            if not work_pass:
                                _record_admission_defer(routed_cand, repo_res, target_machine="", dkey=dkey)
                            continue
                    local_spawned_count += 1
                else:
                    if not allow_remote_spawn:
                        continue
                    cand_mach = (routed_cand.machine or "").strip()
                    if cfg.preflight_admission:
                        hw_res = check_host_hardware_capability(
                            routed_cand,
                            target_machine=cand_mach,
                            host_desktop_capabilities=host_desktop_capabilities,
                            cfg=cfg,
                            host_capabilities=host_capabilities,
                            no_desktop_worker_online=is_master and not has_online_desktop_worker,
                        )
                        if not hw_res.admitted:
                            if not work_pass:
                                _record_admission_defer(routed_cand, hw_res, target_machine=cand_mach, dkey=dkey)
                            continue
                        repo_res = check_repo_readiness(
                            routed_cand,
                            target_machine=cand_mach,
                            repo_catalog=repo_catalog,
                            worker_issue_paths=worker_issue_paths if worker_issue_paths else None,
                            worker_repo_paths=worker_repo_paths if worker_repo_paths else None,
                            require_beads=True,
                            require_local_exists=False,
                            repo_readiness_fn=repo_readiness_fn,
                        )
                        if not repo_res.admitted:
                            if not work_pass:
                                _record_admission_defer(routed_cand, repo_res, target_machine=cand_mach, dkey=dkey)
                            continue
                    if not _worker_has_slot(cand_mach, work_pass=work_pass):
                        if heavy_req is not None and not heavy_req.fallback_to_master:
                            if not work_pass:
                                skipped_incapable.append(
                                    {
                                        "issue_id": routed_cand.issue_id,
                                        "repo": routed_cand.repo,
                                        "repo_path": routed_cand.repo_path,
                                        "reasons": ["heavy_build_worker_unavailable"],
                                    }
                                )
                            continue
                        local_rpath = local_issue_map.get(canon_issue_key)
                        if is_master and local_rpath and canon_issue_key not in terminal_canon_keys:
                            local_try = replace(routed_cand, machine="", repo=canon_repo, repo_path=local_rpath)
                            if cfg.preflight_admission:
                                ov_hw = check_host_hardware_capability(
                                    local_try,
                                    target_machine="",
                                    host_desktop_capabilities=host_desktop_capabilities,
                                    cfg=cfg,
                                    host_capabilities=host_capabilities,
                                    no_desktop_worker_online=False,
                                )
                                if not ov_hw.admitted:
                                    if not work_pass:
                                        _record_admission_defer(local_try, ov_hw, target_machine="", dkey=dkey)
                                    continue
                                ov_repo = check_repo_readiness(
                                    local_try,
                                    target_machine="",
                                    repo_catalog=repo_catalog,
                                    local_issue_paths=local_issue_paths if repo_catalog is not None else None,
                                    require_beads=True,
                                    require_local_exists=require_repo_exists,
                                    repo_readiness_fn=repo_readiness_fn,
                                )
                                if not ov_repo.admitted:
                                    if not work_pass:
                                        _record_admission_defer(local_try, ov_repo, target_machine="", dkey=dkey)
                                    continue
                            if _master_candidate_eligible(local_try, record_skip=not work_pass, work_pass=work_pass):
                                routed_cand = local_try
                                routed_local = True
                                local_spawned_count += 1
                                if heavy_req is not None:
                                    heavy_decision_meta = {
                                        "dedupe_key": dkey,
                                        "issue_id": cand.issue_id,
                                        "repo": canon_repo,
                                        "profile": heavy_req.profile,
                                        "rule_name": heavy_req.rule_name,
                                        "target_host": "local",
                                        "routed_by": "proactive_heavy_build",
                                        "fallback_used": True,
                                        "fallback_reason": f"worker_full:{cand_mach}",
                                        "ranked_workers": list(heavy_ranked_workers),
                                    }
                            else:
                                continue
                        else:
                            continue
                    else:
                        if not is_repo_autospawn_enabled(
                            cfg,
                            routed_cand.repo,
                            repo_path=routed_cand.repo_path,
                            machine=routed_cand.machine,
                            for_master_local=False,
                        ):
                            continue
                        worker_spawned_counts[cand_mach] = worker_spawned_counts.get(cand_mach, 0) + 1

                spawn_actions.append(routed_cand)
                spawned_keys.add(dkey)
                if heavy_decision_meta is not None:
                    routing_decisions.append(heavy_decision_meta)
                if norm_t:
                    spawned_norm_titles.add((canon_repo, norm_t))

    proposals: list[ProactiveCandidate] = []
    if cfg.max_proposals_per_tick > 0:
        covered_norm_titles: set[tuple[str, str]] = set()
        for prop in pending_proposals:
            if prop.status == "pending" and prop.title:
                nk = normalize_issue_title_key(prop.title)
                if nk:
                    covered_norm_titles.add((canonical_repo_name(prop.repo, prop.repo_path, prop.machine), nk))
        for cand in eligible:
            dkey = cand.dedupe_key()
            triage = triage_by_key.get(dkey)
            is_covered = (
                dkey in spawned_keys
                or dkey in admission_deferred_keys
                or dkey in recent_spawned_keys
                or dkey in recent_proposed_keys
                or dkey in verified_easy_fix_keys
                or dkey in escalated_proposal_keys
                or (
                    triage is not None
                    and triage.verdict in ("manual_decision", "work")
                    and _triage_is_current(triage, cand)
                    and ref_now < triage.snooze_until
                )
            )
            if is_covered:
                nk = normalize_issue_title_key(cand.title)
                if nk:
                    covered_norm_titles.add((canonical_repo_name(cand.repo, cand.repo_path, cand.machine), nk))

        for max_prio in (2, 3):
            if len(proposals) >= cfg.max_proposals_per_tick:
                break
            for cand in eligible:
                if len(proposals) >= cfg.max_proposals_per_tick:
                    break
                if cand.priority > max_prio or (max_prio == 3 and cand.priority <= 2):
                    continue
                dkey = cand.dedupe_key()
                if (
                    dkey in spawned_keys
                    or dkey in admission_deferred_keys
                    or dkey in recent_spawned_keys
                    or dkey in recent_proposed_keys
                    or dkey in verified_easy_fix_keys
                    or dkey in escalated_proposal_keys
                ):
                    continue
                triage = triage_by_key.get(dkey)
                if (
                    triage is not None
                    and triage.verdict in ("manual_decision", "work")
                    and _triage_is_current(triage, cand)
                    and ref_now < triage.snooze_until
                ):
                    continue
                canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
                norm_t = normalize_issue_title_key(cand.title)
                if norm_t and (canon_repo, norm_t) in covered_norm_titles:
                    continue
                if norm_t:
                    covered_norm_titles.add((canon_repo, norm_t))
                proposals.append(cand)

    release_alerts: list[dict[str, Any]] = []
    if cfg.max_release_alerts_per_tick > 0:
        deduped_releases: dict[str, ReleaseRecord] = {}
        for rel in releases:
            if rel.status not in _RELEASE_ALERT_STATUSES:
                continue
            dkey = release_alert_dedupe_key(rel)
            existing_rel = deduped_releases.get(dkey)
            if existing_rel is None:
                deduped_releases[dkey] = rel
            else:
                deduped_releases[dkey] = _choose_release_alert(
                    existing_rel,
                    rel,
                    prefer_remote=prefer_remote,
                    preferred_worker=cfg.preferred_worker,
                )

        filtered_releases: list[tuple[str, ReleaseRecord]] = []
        for dkey, rel in deduped_releases.items():
            if dkey in recent_release_alert_keys or dkey in escalated_proposal_keys:
                continue
            if _release_triage_suppressed(rel, triage_by_key.get(dkey), ref_now):
                continue
            if rel.status == "ci_failed" and _has_existing_ci_fix_bead_or_lane(
                rel,
                candidates=deduped_candidates,
                active_lanes=active_lanes_list,
            ):
                continue
            filtered_releases.append((dkey, rel))

        def _release_sort_key(item: tuple[str, ReleaseRecord]) -> tuple[int, int, int, int, float, str]:
            dkey, rel = item
            disabled = (
                1
                if is_repo_disabled(
                    rel.repo_name,
                    cfg.disabled_repos,
                    repo_path=rel.repo_root,
                    machine=rel.machine,
                    repo_slug=rel.repo_slug or "",
                )
                else 0
            )
            rank = repo_priority_rank(
                rel.repo_name,
                cfg.repo_priority,
                repo_path=rel.repo_root,
                machine=rel.machine,
                repo_slug=rel.repo_slug or "",
            )
            return (
                _RELEASE_ALERT_PRIORITY.get(rel.status, 99),
                disabled,
                0 if rank is not None else 1,
                rank if rank is not None else 0,
                -float(rel.updated_at or 0.0),
                dkey,
            )

        filtered_releases.sort(key=_release_sort_key)

        remaining_slots = max(0, effective_slots - len(spawn_actions))
        remaining_local_slots = (
            max(0, cfg.master_max_auto_lanes - (local_active_count + local_spawned_count))
            if is_master
            else remaining_slots
        )

        for dkey, rel in filtered_releases[: cfg.max_release_alerts_per_tick]:
            triage_id = release_alert_triage_id(rel)
            can_auto_spawn = False
            can_label_auto_factory = False
            block_reason = ""

            if rel.status != "ci_failed":
                block_reason = "non_ci_failed_status"
            elif cfg.mode == "propose":
                block_reason = "mode_propose"
            else:
                rel_is_local = not (rel.machine or "").strip()
                repo_allow = (cfg.master_allow_repos or cfg.allow_repos) if (is_master and rel_is_local) else cfg.allow_repos
                if rel_is_local and not allow_local_spawn:
                    if is_master and workers_tuple:
                        block_reason = "waiting_for_worker"
                    else:
                        block_reason = execution_mode
                elif not rel_is_local and not allow_remote_spawn:
                    block_reason = "remote_spawn_disabled"
                elif is_repo_disabled(
                    rel.repo_name,
                    cfg.disabled_repos,
                    repo_path=rel.repo_root,
                    machine=rel.machine,
                    repo_slug=rel.repo_slug or "",
                ):
                    block_reason = "repo_disabled"
                elif cfg.mode == "propose_and_labeled" and repo_allow and not _release_matches_allowlist(rel, repo_allow):
                    block_reason = "repo_not_allowed"
                elif cfg.mode == "auto_spawn" and not _release_matches_allowlist(rel, repo_allow):
                    block_reason = "repo_not_allowed"
                elif is_master and rel_is_local and host_capabilities is not None and not host_capabilities.capable:
                    block_reason = "host_incapable"
                elif not (rel.repo_root or "").strip():
                    block_reason = "missing_repo_root"
                else:
                    if is_master and rel_is_local and repo_capability_fn is not None:
                        probe_cand = ProactiveCandidate(
                            issue_id=triage_id,
                            title=rel.repo_name,
                            priority=1,
                            status="open",
                            repo=rel.repo_name,
                            repo_path=rel.repo_root,
                            machine=rel.machine,
                        )
                        cap_ok, cap_reasons = _extract_capability_verdict(repo_capability_fn(probe_cand))
                        if not cap_ok:
                            block_reason = cap_reasons[0] if cap_reasons else "repo_incapable"

                    if not block_reason:
                        can_label_auto_factory = True
                        rel_machine = (rel.machine or "").strip()
                        rel_worker_cap = effective_worker_auto_lanes(cfg, rel_machine) if not rel_is_local else None
                        if is_master and rel_is_local:
                            avail = min(remaining_slots, remaining_local_slots)
                        elif not rel_is_local and rel_worker_cap is not None:
                            worker_used = worker_active_counts.get(rel_machine, 0) + worker_spawned_counts.get(rel_machine, 0)
                            avail = min(remaining_slots, max(0, rel_worker_cap - worker_used))
                        else:
                            avail = remaining_slots
                        if avail > 0:
                            can_auto_spawn = True
                            remaining_slots -= 1
                            if is_master and rel_is_local:
                                remaining_local_slots -= 1
                            elif not rel_is_local and rel_machine:
                                worker_spawned_counts[rel_machine] = worker_spawned_counts.get(rel_machine, 0) + 1
                        else:
                            block_reason = "no_available_slots"

            release_alerts.append(
                {
                    "release_id": rel.release_id,
                    "raw_release_id": _raw_release_id(rel),
                    "dedupe_key": dkey,
                    "triage_issue_id": triage_id,
                    "repo_name": rel.repo_name,
                    "repo_slug": rel.repo_slug or "",
                    "repo_root": rel.repo_root,
                    "base_branch": rel.base_branch,
                    "commit_sha": rel.commit_sha,
                    "issue_id": rel.issue_id or "",
                    "lane_id": rel.lane_id or "",
                    "pr_number": rel.pr_number,
                    "pr_url": rel.pr_url or "",
                    "status": rel.status,
                    "machine": rel.machine,
                    "failed_checks": list(rel.failed_checks),
                    "error_summary": rel.error_summary or rel.rollout_detail or "",
                    "rollout_detail": rel.rollout_detail or "",
                    "ci_log_report_path": _extract_ci_log_report_path(rel.rollout_detail),
                    "deploy_log_path": rel.deploy_log_path or "",
                    "ci_logs_cmd": _build_ci_logs_cmd(rel),
                    "updated_at": rel.updated_at,
                    "can_auto_spawn": can_auto_spawn,
                    "can_label_auto_factory": can_label_auto_factory,
                    "auto_spawn_block_reason": block_reason,
                }
            )

    return ProactiveTickPlan(
        skipped=False,
        active_lanes=active_count,
        held_lanes=held_count,
        available_slots=effective_slots,
        spawn_actions=tuple(spawn_actions),
        proposals=tuple(proposals),
        release_alerts=tuple(release_alerts),
        execution_mode=execution_mode,
        online_workers=workers_tuple,
        host_capable=host_capable,
        host_block_reasons=host_block_reasons,
        skipped_incapable=tuple(skipped_incapable),
        admission_deferred=tuple(admission_deferred),
        freshness_warnings=tuple(freshness_warnings),
        routing_decisions=tuple(routing_decisions),
    )


def gather_proactive_worker_repo_paths(
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
) -> dict[str, dict[str, str]]:
    """Map worker machine -> {canonical_repo: raw_repo_path} from fleet snapshots."""
    out: dict[str, dict[str, str]] = {}
    for snap in remote_snapshots:
        if not snap.ok or snap.role != "worker" or not snap.machine:
            continue
        rb = snap.beads_snapshot or {}
        repo_map = out.setdefault(snap.machine, {})
        for raw_path in rb.get("repo_paths") or []:
            path_str = str(raw_path or "").strip()
            if not path_str:
                continue
            raw_p = split_machine_key(path_str)[1] if not path_str.startswith("/") else path_str
            clean_p = raw_p.strip()
            if not clean_p:
                continue
            canon_repo = canonical_repo_name("", path_str, snap.machine)
            if canon_repo and canon_repo not in repo_map:
                repo_map[canon_repo] = clean_p
        for raw_issue in rb.get("issues") or []:
            if isinstance(raw_issue, BeadIssue):
                issue_repo = raw_issue.repo or ""
                path_str = str(raw_issue.repo_path or "").strip()
            elif isinstance(raw_issue, Mapping):
                issue_repo = str(raw_issue.get("repo") or "")
                path_str = str(raw_issue.get("repo_path") or "").strip()
            else:
                continue
            if not path_str:
                continue
            raw_p = split_machine_key(path_str)[1] if not path_str.startswith("/") else path_str
            clean_p = raw_p.strip()
            if not clean_p:
                continue
            canon_repo = canonical_repo_name(issue_repo, path_str, snap.machine)
            if canon_repo and canon_repo not in repo_map:
                repo_map[canon_repo] = clean_p
    return out


def gather_proactive_host_issue_paths(
    local_beads_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
) -> tuple[dict[tuple[str, str], str], dict[str, dict[tuple[str, str], str]]]:
    """Build `(canonical_repo, issue_id) -> repo_path` maps for local Master HQ and connected workers."""
    local_map: dict[tuple[str, str], str] = {}
    for issue in local_beads_snapshot.get("issues") or []:
        if not isinstance(issue, BeadIssue):
            continue
        if issue.status.strip().lower() not in ("open", "ready"):
            continue
        canon_repo = canonical_repo_name(issue.repo, issue.repo_path, "")
        if canon_repo and issue.id and issue.repo_path:
            local_map[(canon_repo, issue.id)] = issue.repo_path

    worker_map: dict[str, dict[tuple[str, str], str]] = {}
    for snap in remote_snapshots:
        if not snap.ok or snap.role != "worker" or not snap.machine:
            continue
        rb = snap.beads_snapshot or {}
        per_worker: dict[tuple[str, str], str] = {}
        for issue in rb.get("issues") or []:
            if not isinstance(issue, BeadIssue):
                continue
            if issue.status.strip().lower() not in ("open", "ready"):
                continue
            canon_repo = canonical_repo_name(issue.repo, issue.repo_path, snap.machine)
            if canon_repo and issue.id and issue.repo_path:
                per_worker[(canon_repo, issue.id)] = issue.repo_path
        if per_worker:
            worker_map[snap.machine] = per_worker
    return local_map, worker_map


def merge_proactive_closed_issues(
    local_beads_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
) -> dict[str, str]:
    """Merge closed-issue timestamp maps from local and online remote beads snapshots."""
    merged_closed = _normalize_closed_map(local_beads_snapshot.get("closed_issues"))
    for snap in remote_snapshots:
        if not snap.ok:
            continue
        rb = snap.beads_snapshot or {}
        for ck, cv in _normalize_closed_map(rb.get("closed_issues"), machine=snap.machine).items():
            existing_ts = parse_iso_timestamp(merged_closed.get(ck, ""))
            cand_ts = parse_iso_timestamp(cv)
            if existing_ts is None or (cand_ts is not None and cand_ts > existing_ts):
                merged_closed[ck] = cv
    return merged_closed


def gather_proactive_candidates(
    local_beads_snapshot: Mapping[str, Any],
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
    *,
    auto_spawn_label: str = DEFAULT_AUTO_SPAWN_LABEL,
    labeled_reader: Callable[[str | Path, str], list[BeadIssue]] | None = None,
    preferred_worker: str = "",
    prefer_remote: bool = False,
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
    merged_closed = merge_proactive_closed_issues(local_beads_snapshot, remote_snapshots)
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
                issue_type=issue.issue_type,
                description=issue.description,
                dependency_count=getattr(issue, "dependency_count", 0),
            )
        )

    for snap in remote_snapshots:
        if not snap.ok:
            continue
        rb = snap.beads_snapshot or {}
        remote_labeled_map = (rb.get("labeled_issues") or {}).get(auto_spawn_label) or {}
        for issue in rb.get("issues") or []:
            if not isinstance(issue, BeadIssue):
                continue
            repo_labeled_ids = set(remote_labeled_map.get(issue.repo_path) or ())
            if not repo_labeled_ids:
                _, raw_rpath = split_machine_key(issue.repo_path)
                repo_labeled_ids = set(remote_labeled_map.get(raw_rpath) or ())
            remote_labels: tuple[str, ...] = (auto_spawn_label,) if issue.id in repo_labeled_ids else ()
            out.append(
                ProactiveCandidate(
                    issue_id=issue.id,
                    title=issue.title,
                    priority=issue.priority,
                    status=issue.status,
                    repo=issue.repo,
                    repo_path=issue.repo_path,
                    machine=snap.machine,
                    labels=remote_labels,
                    created_at=issue.created_at,
                    updated_at=issue.updated_at,
                    issue_type=issue.issue_type,
                    description=issue.description,
                    dependency_count=getattr(issue, "dependency_count", 0),
                )
            )
    return dedupe_proactive_candidates(
        out,
        closed_issues=merged_closed,
        preferred_worker=preferred_worker,
        prefer_remote=prefer_remote,
    )


_FUTURE_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def compute_candidate_tier_facts(
    cand: ProactiveCandidate,
    all_candidates: Sequence[ProactiveCandidate] = (),
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Deterministic code-computed facts fed to Jev Gate 10 (`subagent_tier`)."""
    ref_now = time.time() if now is None else float(now)
    canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
    norm_title = cand.title.strip().lower()
    has_dup = False
    if norm_title:
        for other in all_candidates:
            if other.issue_id == cand.issue_id:
                continue
            if canonical_repo_name(other.repo, other.repo_path, other.machine) == canon_repo:
                if other.title.strip().lower() == norm_title:
                    has_dup = True
                    break
    mentions_future = False
    for match in _FUTURE_DATE_RE.findall(cand.title or ""):
        ts = parse_iso_timestamp(f"{match}T00:00:00Z")
        if ts is not None and ts > ref_now + 86400.0:
            mentions_future = True
            break
    return {
        "has_exact_title_duplicate": has_dup,
        "mentions_future_date": mentions_future,
    }


def _open_proposal_alert(
    ledger: FactoryLedger,
    *,
    dedupe_key: str,
    issue_id: str,
    repo: str,
    repo_path: str,
    machine: str,
    title: str,
    priority: int,
    source: str,
    reason_line: str,
    now: float,
) -> tuple[str, bool]:
    """Open or update a persistent human alert for an unattended proactive proposal."""
    repo_label = f"{machine}/{repo}" if machine and repo else (repo or machine or "repo")
    alert_title = f"[proactive] P{priority} {repo_label} {issue_id}: {title}"[:160]
    on_part = f"--on {machine} " if machine else ""
    target_path = repo_path or repo_label
    body_lines = [
        f"Bead: {issue_id} ({repo or repo_label})",
        title,
        "",
        reason_line,
        f"Spawn: factory-ctl {on_part}spawn --repo {target_path} {issue_id} --no-focus",
    ]
    alert, created = ledger.open_alert(
        alert_title,
        body="\n".join(line for line in body_lines if line is not None),
        source=source,
        issue_id=issue_id,
        repo=repo,
        repo_path=repo_path,
        machine=machine,
        dedupe_key=dedupe_key,
        now=now,
    )
    ledger.link_proactive_proposal_alert(dedupe_key, alert.alert_id, now=now)
    return (alert.alert_id, created)


def reconcile_proactive_proposals(
    *,
    ledger: FactoryLedger,
    lanes: Sequence[LaneRecord] = (),
    releases: Sequence[ReleaseRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    escalation_timeout_s: float = DEFAULT_PROPOSAL_ESCALATION_S,
    renudge_fn: Callable[[Sequence[ProactiveProposalRecord]], bool] | None = None,
    max_renudge_multiplier: float = 4.0,
    now: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Sync pending proactive proposals with lanes/releases/triages and re-nudge or escalate unattended proposals."""
    ref_now = time.time() if now is None else float(now)
    pending = ledger.list_proactive_proposals(status="pending")
    if not pending:
        return {"checked": 0, "resolved": [], "escalated": [], "renudged": []}

    active_lanes = [ln for ln in lanes if ln.status not in TERMINAL_LANE_STATUSES]
    lane_by_issue: dict[str, LaneRecord] = {}
    lane_by_machine_issue: dict[tuple[str, str], LaneRecord] = {}
    for ln in active_lanes:
        lane_by_issue.setdefault(ln.issue_id, ln)
        lane_by_machine_issue.setdefault((ln.machine or "", ln.issue_id), ln)

    release_by_id: dict[str, ReleaseRecord] = {}
    release_by_key: dict[tuple[str, str], ReleaseRecord] = {}
    for rel in releases:
        raw_id = _raw_release_id(rel)
        if raw_id:
            release_by_id.setdefault(raw_id, rel)
            release_by_key.setdefault((rel.machine or "", raw_id), rel)
        if rel.release_id:
            release_by_id.setdefault(rel.release_id, rel)

    triage_by_key: dict[str, ProactiveTriageRecord] = {}
    for rec in triage_records:
        tkey = canonical_dedupe_key(rec.dedupe_key, repo=rec.repo, issue_id=rec.issue_id)
        if not tkey:
            continue
        prev = triage_by_key.get(tkey)
        if prev is None or rec.triaged_at >= prev.triaged_at:
            triage_by_key[tkey] = rec

    open_alert_ids = {a.alert_id for a in ledger.list_alerts(open_only=True)}
    resolved: list[str] = []
    escalated: list[dict[str, Any]] = []
    renudge_due: list[ProactiveProposalRecord] = []
    renudged: list[dict[str, Any]] = []

    for prop in pending:
        dkey = canonical_dedupe_key(prop.dedupe_key, repo=prop.repo, issue_id=prop.issue_id)
        matched_lane = lane_by_machine_issue.get((prop.machine or "", prop.issue_id)) or lane_by_issue.get(prop.issue_id)
        if matched_lane is not None:
            if not dry_run:
                ledger.resolve_proactive_proposals(
                    dedupe_key=prop.dedupe_key,
                    status="spawned",
                    lane_id=matched_lane.lane_id,
                    now=ref_now,
                )
                ledger.resolve_alerts(dedupe_key=prop.dedupe_key, resolved_by="lane_spawned", now=ref_now)
            resolved.append(prop.dedupe_key)
            continue

        triage = triage_by_key.get(dkey) or triage_by_key.get(prop.dedupe_key)
        if triage is not None and triage.triaged_at >= prop.proposed_at:
            if not dry_run:
                ledger.resolve_proactive_proposals(
                    dedupe_key=prop.dedupe_key,
                    status="triaged",
                    verdict=triage.verdict,
                    reason=triage.reason,
                    now=ref_now,
                )
                if triage.verdict in ("stale", "easy_fix", "work"):
                    ledger.resolve_alerts(
                        dedupe_key=prop.dedupe_key,
                        exclude_sources=tuple(sorted(_PROTECTED_ALERT_SOURCES)),
                        resolved_by=f"triage_{triage.verdict}",
                        now=ref_now,
                    )
                else:
                    for al in ledger.list_alerts(open_only=True):
                        if al.source in _PROACTIVE_PENDING_ALERT_SOURCES and (
                            al.dedupe_key == prop.dedupe_key
                            or al.alert_id == prop.alert_id
                        ):
                            ledger.resolve_alerts(
                                alert_id=al.alert_id,
                                resolved_by=f"triage_{triage.verdict}",
                                now=ref_now,
                            )
            resolved.append(prop.dedupe_key)
            continue

        if prop.kind == "release_alert":
            rel_id = str((prop.meta or {}).get("release_id") or "").strip()
            matched_rel = (
                release_by_key.get((prop.machine or "", rel_id)) or release_by_id.get(rel_id)
                if rel_id
                else None
            )
            if matched_rel is not None and matched_rel.status not in _RELEASE_ALERT_STATUSES:
                if not dry_run:
                    ledger.resolve_proactive_proposals(
                        dedupe_key=prop.dedupe_key,
                        status="triaged",
                        verdict="stale",
                        reason=f"release_{matched_rel.status}",
                        now=ref_now,
                    )
                    ledger.resolve_alerts(dedupe_key=prop.dedupe_key, resolved_by=f"release_{matched_rel.status}", now=ref_now)
                resolved.append(prop.dedupe_key)
                continue

        has_open_alert = bool(prop.alert_id and prop.alert_id in open_alert_ids)
        if prop.alert_id and not has_open_alert:
            if not dry_run:
                ledger.resolve_proactive_proposals(
                    dedupe_key=prop.dedupe_key,
                    status="dismissed",
                    now=ref_now,
                )
            resolved.append(prop.dedupe_key)
            continue

        age_s = max(0.0, ref_now - prop.proposed_at)
        if escalation_timeout_s > 0 and age_s >= escalation_timeout_s and not has_open_alert:
            if renudge_fn is not None and age_s < escalation_timeout_s * max(1.0, float(max_renudge_multiplier)):
                renudge_due.append(prop)
                continue
            if dry_run:
                escalated.append({"dedupe_key": prop.dedupe_key, "issue_id": prop.issue_id, "dry_run": True})
                continue
            mins = max(1, int(age_s // 60))
            target_desc = prop.fallback_target or "proactive"
            alert_id, created = _open_proposal_alert(
                ledger,
                dedupe_key=prop.dedupe_key,
                issue_id=prop.issue_id,
                repo=prop.repo,
                repo_path=prop.repo_path,
                machine=prop.machine,
                title=prop.title or prop.issue_id,
                priority=prop.priority,
                source="proactive_timeout",
                reason_line=f"No triage verdict recorded after {mins}m (sent to {target_desc}).",
                now=ref_now,
            )
            if created:
                ledger.record_event(
                    "proactive_escalated",
                    {
                        "dedupe_key": prop.dedupe_key,
                        "issue_id": prop.issue_id,
                        "repo": prop.repo,
                        "alert_id": alert_id,
                        "reason": "triage_timeout",
                        "age_seconds": round(age_s, 1),
                    },
                )
            escalated.append({"dedupe_key": prop.dedupe_key, "issue_id": prop.issue_id, "alert_id": alert_id})

    if renudge_due and renudge_fn is not None:
        if dry_run:
            renudged = [{"dedupe_key": p.dedupe_key, "issue_id": p.issue_id, "dry_run": True} for p in renudge_due]
        else:
            delivered_renudge = False
            try:
                delivered_renudge = bool(renudge_fn(renudge_due))
            except Exception:
                delivered_renudge = False
            if delivered_renudge:
                for p in renudge_due:
                    renudged.append({"dedupe_key": p.dedupe_key, "issue_id": p.issue_id})
                ledger.record_event(
                    "proactive_renudge",
                    {
                        "count": len(renudge_due),
                        "issue_ids": [p.issue_id for p in renudge_due],
                    },
                )
            else:
                # Proactive itself is unreachable; raise ONE consolidated health alert rather than N raw bead alerts.
                alert, created = ledger.open_alert(
                    "[proactive] Coordinator unresponsive — pending proposals awaiting triage",
                    body=(
                        f"{len(renudge_due)} pending proposal(s) could not be re-nudged to proactive: "
                        + ", ".join(p.issue_id for p in renudge_due[:6])
                        + "\nDecision: Restart or resume the proactive coordinator?"
                        + "\nOptions:\n1) (Recommended) Restart/check factory-proactive pane\n2) Pause proactive coordinator"
                        + "\nRecommended: Option 1"
                    ),
                    source="proactive_stalled",
                    dedupe_key="proactive:stalled",
                    now=ref_now,
                )
                if created:
                    escalated.append({"dedupe_key": "proactive:stalled", "issue_id": "", "alert_id": alert.alert_id})

    return {"checked": len(pending), "resolved": resolved, "escalated": escalated, "renudged": renudged}


def _collect_beads_resolution_index(
    local_beads_snapshot: Mapping[str, Any] | None,
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
) -> tuple[dict[str, set[str]], set[str], dict[str, str], set[str]]:
    """Build `(clean_open_by_canon_repo, all_open_ids, closed_map, closed_issue_ids)` from beads snapshots."""
    clean_open_by_repo: dict[str, set[str]] = {}
    all_open_ids: set[str] = set()
    closed_map: dict[str, str] = {}

    def _ingest_snapshot(snap: Mapping[str, Any], *, machine: str) -> None:
        errors = snap.get("errors") or {}
        err_keys = {str(k) for k in errors}
        open_by_path: dict[str, set[str]] = {}
        for issue in snap.get("issues") or ():
            if isinstance(issue, BeadIssue):
                iid, st, rname, rpath = issue.id, issue.status, issue.repo, issue.repo_path
            elif isinstance(issue, Mapping):
                iid = str(issue.get("id") or "")
                st = str(issue.get("status") or "")
                rname = str(issue.get("repo") or "")
                rpath = str(issue.get("repo_path") or "")
            else:
                continue
            if not iid or st.strip().lower() in EXCLUDED_STATUSES:
                continue
            all_open_ids.add(iid)
            if rpath:
                open_by_path.setdefault(rpath, set()).add(iid)
            canon = canonical_repo_name(rname, rpath, machine)
            if canon:
                open_by_path.setdefault(f"__canon__:{canon}", set()).add(iid)

        for raw_rp in snap.get("repo_paths") or ():
            rp = str(raw_rp)
            rname = Path(rp).name or rp
            if rp in err_keys or rname in err_keys:
                continue
            canon = canonical_repo_name(rname, rp, machine)
            if not canon:
                continue
            ids = open_by_path.get(rp)
            if ids is None:
                ids = open_by_path.get(f"__canon__:{canon}", set())
            clean_open_by_repo[canon] = set(ids)

        for ck, cv in _normalize_closed_map(snap.get("closed_issues"), machine=machine).items():
            prev = closed_map.get(ck, "")
            if not prev or cv > prev:
                closed_map[ck] = cv

    if local_beads_snapshot is not None:
        _ingest_snapshot(local_beads_snapshot, machine="")
    for rsnap in remote_snapshots:
        if rsnap.ok and rsnap.beads_snapshot:
            _ingest_snapshot(rsnap.beads_snapshot, machine=rsnap.machine)

    closed_issue_ids: set[str] = set()
    for ck in closed_map:
        if ":" in ck:
            closed_issue_ids.add(ck.split(":", 1)[1])
        else:
            closed_issue_ids.add(ck)
    return (clean_open_by_repo, all_open_ids, closed_map, closed_issue_ids)


def reconcile_stale_alerts(
    *,
    ledger: FactoryLedger,
    lanes: Sequence[LaneRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    local_beads_snapshot: Mapping[str, Any] | None = None,
    remote_snapshots: Sequence[RemoteHostSnapshot] = (),
    proposal_alert_ttl_s: float = DEFAULT_PROPOSAL_ALERT_TTL_S,
    now: float | None = None,
    dry_run: bool = False,
) -> list[dict[str, str]]:
    """Auto-resolve open alerts whose beads closed, spawned lanes, triaged, or expired."""
    open_alerts = ledger.list_alerts(open_only=True)
    if not open_alerts:
        return []

    ref_now = time.time() if now is None else float(now)
    lanes_by_issue: dict[str, list[LaneRecord]] = {}
    for ln in lanes:
        if ln.issue_id:
            lanes_by_issue.setdefault(ln.issue_id, []).append(ln)

    triage_by_key: dict[str, ProactiveTriageRecord] = {}
    triage_by_issue: dict[str, ProactiveTriageRecord] = {}
    for rec in triage_records:
        tkey = canonical_dedupe_key(rec.dedupe_key, repo=rec.repo, issue_id=rec.issue_id)
        if tkey:
            prev = triage_by_key.get(tkey)
            if prev is None or rec.triaged_at >= prev.triaged_at:
                triage_by_key[tkey] = rec
        if rec.issue_id:
            prev_i = triage_by_issue.get(rec.issue_id)
            if prev_i is None or rec.triaged_at >= prev_i.triaged_at:
                triage_by_issue[rec.issue_id] = rec

    has_beads_data = local_beads_snapshot is not None or bool(remote_snapshots)
    if has_beads_data:
        clean_open_by_repo, all_open_ids, closed_map, closed_issue_ids = _collect_beads_resolution_index(
            local_beads_snapshot, remote_snapshots
        )
    else:
        clean_open_by_repo, all_open_ids, closed_map, closed_issue_ids = ({}, set(), {}, set())

    rich_alert_issues: set[tuple[str, str]] = set()
    for al in open_alerts:
        if al.source in ("proactive_notify", "ceo_notify") and not al.lane_id:
            pids, prepo = extract_alert_bead_refs(al.body, title=al.title)
            iids = [al.issue_id.strip()] if (al.issue_id and al.issue_id.strip()) else []
            for bid in pids:
                if bid not in iids:
                    iids.append(bid)
            cr = canonical_repo_name((al.repo or prepo or "").strip(), al.repo_path, al.machine) if (al.repo or prepo or al.repo_path) else ""
            for bid in iids:
                rich_alert_issues.add((cr, bid))
                rich_alert_issues.add(("", bid))

    resolved: list[dict[str, str]] = []
    for al in open_alerts:
        if al.source in _PROTECTED_ALERT_SOURCES or al.lane_id:
            continue

        parsed_ids, parsed_repo = extract_alert_bead_refs(al.body, title=al.title)
        all_bead_ids: list[str] = []
        if al.issue_id and al.issue_id.strip():
            all_bead_ids.append(al.issue_id.strip())
        for bid in parsed_ids:
            if bid not in all_bead_ids:
                all_bead_ids.append(bid)

        eff_repo = (al.repo or parsed_repo or "").strip()
        canon_repo = canonical_repo_name(eff_repo, al.repo_path, al.machine) if (eff_repo or al.repo_path) else ""
        is_proposal_notify = al.source == "ceo_notify" and (al.title or "").strip().startswith("Proposal:")
        is_proactive_pending = al.source in _PROACTIVE_PENDING_ALERT_SOURCES

        resolved_by = ""

        if has_beads_data and all_bead_ids:
            def _is_bead_closed(iid: str) -> bool:
                if canon_repo:
                    if f"{canon_repo}:{iid}" in closed_map:
                        return True
                    if canon_repo in clean_open_by_repo:
                        return iid not in clean_open_by_repo[canon_repo]
                    return False
                if eff_repo:
                    matching_open = [ids for rk, ids in clean_open_by_repo.items() if rk == eff_repo or rk.endswith(f"/{eff_repo}")]
                    if len(matching_open) == 1:
                        return iid not in matching_open[0]
                    matching_closed = any(ck == f"{eff_repo}:{iid}" or ck.endswith(f"/{eff_repo}:{iid}") for ck in closed_map)
                    if matching_closed:
                        return True
                return iid in closed_issue_ids and iid not in all_open_ids

            if all(_is_bead_closed(iid) for iid in all_bead_ids):
                resolved_by = "bead_closed"

        if not resolved_by and (is_proactive_pending or is_proposal_notify) and all_bead_ids:
            for iid in all_bead_ids:
                matched_lanes = lanes_by_issue.get(iid) or []
                if any(
                    (not eff_repo or ln.repo_name == eff_repo or canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine) == canon_repo)
                    and (ln.status not in TERMINAL_LANE_STATUSES or ln.updated_at >= al.created_at)
                    for ln in matched_lanes
                ):
                    resolved_by = "lane_spawned"
                    break

        if not resolved_by and (is_proactive_pending or is_proposal_notify):
            matched_triage: ProactiveTriageRecord | None = None
            if al.dedupe_key:
                matched_triage = triage_by_key.get(al.dedupe_key)
            if matched_triage is None and all_bead_ids:
                for iid in all_bead_ids:
                    dkey = canonical_dedupe_key("", repo=eff_repo, issue_id=iid)
                    matched_triage = triage_by_key.get(dkey) or triage_by_key.get(f"{canon_repo}:{iid}") or triage_by_issue.get(iid)
                    if matched_triage is not None:
                        break
            if matched_triage is not None:
                if is_proactive_pending and matched_triage.triaged_at >= al.created_at:
                    resolved_by = f"triage_{matched_triage.verdict}"
                elif is_proposal_notify and matched_triage.verdict in ("stale", "easy_fix", "work"):
                    resolved_by = f"triage_{matched_triage.verdict}"

        if not resolved_by and is_proposal_notify and proposal_alert_ttl_s > 0:
            if (ref_now - al.created_at) >= proposal_alert_ttl_s:
                resolved_by = "proposal_expired"

        if not resolved_by and al.source in ("ceo_notify", "proactive_notify", "kube_watch") and not is_proposal_notify and len(all_bead_ids) == 1:
            iid = all_bead_ids[0]
            matched_lanes = lanes_by_issue.get(iid) or []
            if any(
                ln.status not in TERMINAL_LANE_STATUSES
                and ln.created_at >= al.created_at
                and (not eff_repo or ln.repo_name == eff_repo or canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine) == canon_repo)
                for ln in matched_lanes
            ):
                resolved_by = "lane_spawned"

        if not resolved_by and al.source == "kube_watch" and all_bead_ids:
            if any((canon_repo, iid) in rich_alert_issues or ("", iid) in rich_alert_issues for iid in all_bead_ids):
                resolved_by = "superseded_by_rich_alert"

        if resolved_by:
            if not dry_run:
                ledger.resolve_alerts(
                    alert_id=al.alert_id,
                    resolved_by=resolved_by,
                    now=ref_now,
                )
            resolved.append({"alert_id": al.alert_id, "resolved_by": resolved_by, "issue_id": all_bead_ids[0] if all_bead_ids else ""})

    return resolved


def execute_proactive_plan(
    plan: ProactiveTickPlan,
    *,
    ledger: FactoryLedger,
    spawn_local_fn: Callable[[str, str], dict[str, Any]],
    spawn_remote_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    sync_beads_fn: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    notify_agent_fn: Callable[[str], bool | Mapping[str, Any]] | None = None,
    subagent_tier_fn: Callable[[ProactiveCandidate], Mapping[str, Any]] | None = None,
    fast_path_fn: Callable[[ProactiveCandidate], Mapping[str, Any] | None] | None = None,
    dry_run: bool = False,
    now: float | None = None,
    cfg: ProactiveConfig | None = None,
    repo_catalog: Mapping[str, Any] | Sequence[str] | set[str] | frozenset[str] | None = None,
    repo_readiness_fn: Callable[[ProactiveCandidate], AdmissionCheckResult | RepoCapability | Mapping[str, Any] | bool] | None = None,
    host_desktop_capabilities: Mapping[str, bool] | None = None,
    host_capabilities: HostCapabilities | None = None,
    bead_status_fn: Callable[[ProactiveCandidate], str | Mapping[str, Any] | tuple[str | None, str | None] | None] | None = None,
    bead_detail_fn: Callable[[ProactiveCandidate], Mapping[str, Any] | None] | None = None,
    local_issue_paths: Mapping[tuple[str, str], str] | None = None,
    all_candidates: Sequence[ProactiveCandidate] = (),
    active_lanes: Sequence[LaneRecord] = (),
    triage_records: Sequence[ProactiveTriageRecord] = (),
    open_alerts: Sequence[Any] = (),
    closed_issues: Mapping[str, str] | None = None,
    ci_readiness_fn: Callable[[str], Mapping[str, Any]] | None = None,
    prereq_status_fn: Callable[[str, str], str | Mapping[str, Any] | None] | None = None,
    require_repo_exists: bool = False,
    allow_remote_bead_probe: bool = False,
    preflight_admission: bool = True,
    persistent_queue: bool = False,
) -> dict[str, Any]:
    """Execute a `ProactiveTickPlan` safely, recording audit events in `ledger`."""
    if plan.skipped:
        return {
            "skipped": True,
            "reason": plan.skip_reason,
            "execution_mode": plan.execution_mode,
            "online_workers": list(plan.online_workers),
            "spawned": [],
            "fast_pathed": [],
            "proposed": [],
            "admission_skipped": [],
        }

    ref_now = time.time() if now is None else float(now)
    spawned: list[dict[str, Any]] = []
    fast_pathed: list[dict[str, Any]] = []
    admission_skipped: list[dict[str, Any]] = []
    combined_skipped_incapable: list[dict[str, Any]] = list(plan.skipped_incapable)
    errors: list[str] = []

    for deferred in plan.admission_deferred:
        deferred_copy = dict(deferred)
        admission_skipped.append(deferred_copy)
        if not dry_run:
            _record_admission_outcome(
                ledger,
                deferred_copy,
                event_kind="proactive_admission_deferred",
                execution_mode=plan.execution_mode,
                now=ref_now,
            )

    preflight_enabled = preflight_admission and (cfg.preflight_admission if cfg is not None else True)
    routing_by_key = {
        str(entry.get("dedupe_key") or ""): dict(entry)
        for entry in (plan.routing_decisions or ())
        if isinstance(entry, Mapping) and str(entry.get("dedupe_key") or "")
    }

    for cand in plan.spawn_actions:
        remote_machine, raw_path = split_machine_key(cand.repo_path)
        target_machine = cand.machine or remote_machine
        if preflight_enabled:
            preflight = run_pre_spawn_admission_preflight(
                cand,
                target_machine=target_machine,
                cfg=cfg,
                repo_catalog=repo_catalog,
                local_issue_paths=local_issue_paths,
                repo_readiness_fn=repo_readiness_fn,
                host_desktop_capabilities=host_desktop_capabilities,
                host_capabilities=host_capabilities,
                bead_status_fn=bead_status_fn,
                bead_detail_fn=bead_detail_fn,
                all_candidates=all_candidates,
                active_lanes=active_lanes,
                triage_records=triage_records,
                open_alerts=open_alerts,
                closed_issues=closed_issues,
                prereq_status_fn=prereq_status_fn,
                ci_readiness_fn=ci_readiness_fn,
                check_ci_readiness_live=(not dry_run) or (ci_readiness_fn is not None),
                now=ref_now,
                require_beads=True,
                require_local_exists=require_repo_exists,
                allow_remote_probe=bool(target_machine) and allow_remote_bead_probe and spawn_remote_fn is None and not dry_run,
                check_bead_freshness=(not dry_run) or (bead_status_fn is not None) or (bead_detail_fn is not None),
            )
            if not preflight.admitted:
                skip_entry = _admission_entry_dict(cand, preflight, target_machine=target_machine)
                admission_skipped.append(skip_entry)
                combined_skipped_incapable.append(
                    {
                        "issue_id": cand.issue_id,
                        "repo": cand.repo,
                        "repo_path": cand.repo_path,
                        "reasons": list(preflight.reasons),
                    }
                )
                if not dry_run:
                    _record_admission_outcome(
                        ledger,
                        skip_entry,
                        event_kind="proactive_admission_skipped",
                        execution_mode=plan.execution_mode,
                        now=ref_now,
                    )
                continue
        if not dry_run and fast_path_fn is not None:
            try:
                fp_res = fast_path_fn(cand)
            except Exception as exc:
                fp_res = {"handled": False, "reason": f"fast_path_error:{type(exc).__name__}"}
            if isinstance(fp_res, Mapping) and fp_res.get("handled"):
                fp_dict = dict(fp_res)
                ledger.record_event(
                    "proactive_flash_fast_path",
                    {
                        "dedupe_key": cand.dedupe_key(),
                        "issue_id": cand.issue_id,
                        "repo": cand.repo,
                        "machine": target_machine or "local",
                        "execution_mode": plan.execution_mode,
                        "result": fp_dict,
                    },
                )
                ledger.resolve_proactive_proposals(
                    dedupe_key=cand.dedupe_key(),
                    status="delivered",
                    now=ref_now,
                )
                ledger.resolve_alerts(
                    dedupe_key=cand.dedupe_key(),
                    issue_id=cand.issue_id,
                    repo=cand.repo,
                    resolved_by="flash_fast_path",
                    now=ref_now,
                )
                fast_pathed.append(
                    {
                        "issue_id": cand.issue_id,
                        "repo": cand.repo,
                        "machine": target_machine or "local",
                        "result": fp_dict,
                    }
                )
                continue
        if dry_run:
            spawned.append({"issue_id": cand.issue_id, "repo": cand.repo, "machine": target_machine or "local", "dry_run": True})
            continue
        def _invoke_spawn() -> dict[str, Any]:
            if target_machine:
                if spawn_remote_fn is not None:
                    return spawn_remote_fn(target_machine, raw_path or cand.repo_path, cand.issue_id)
                return run_remote_factory_json(
                    target_machine,
                    ["spawn", "--repo", raw_path or cand.repo_path, cand.issue_id, "--no-focus"],
                    timeout_s=150.0,
                )
            return spawn_local_fn(cand.repo_path, cand.issue_id)

        beads_sync_retried = False
        try:
            try:
                res = _invoke_spawn()
            except Exception as exc:
                if dry_run or sync_beads_fn is None or not is_missing_issue_error(str(exc), cand.issue_id):
                    raise
                canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
                sync_ok = False
                sync_err = ""
                try:
                    sync_res = sync_beads_fn(canon_repo, target_machine)
                    if isinstance(sync_res, Mapping):
                        summary = sync_res.get("summary") if isinstance(sync_res.get("summary"), Mapping) else {}
                        sync_ok = bool(summary.get("ok", sync_res.get("ok", True)))
                        sync_err = str(sync_res.get("error") or "")
                    else:
                        sync_ok = bool(sync_res)
                except Exception as sync_exc:
                    sync_ok = False
                    sync_err = str(sync_exc)
                ledger.record_event(
                    "proactive_beads_sync",
                    {
                        "trigger": "missing_issue_retry",
                        "dedupe_key": cand.dedupe_key(),
                        "issue_id": cand.issue_id,
                        "repo": canon_repo,
                        "machine": target_machine or "local",
                        "ok": sync_ok,
                        "error": sync_err,
                    },
                )
                beads_sync_retried = True
                res = _invoke_spawn()
            spawn_payload: dict[str, Any] = {
                "dedupe_key": cand.dedupe_key(),
                "issue_id": cand.issue_id,
                "repo": cand.repo,
                "machine": target_machine or "local",
                "execution_mode": plan.execution_mode,
                "result": res,
            }
            routing_decision = routing_by_key.get(cand.dedupe_key())
            if routing_decision:
                spawn_payload["routing_decision"] = routing_decision
            if beads_sync_retried:
                spawn_payload["beads_sync_retried"] = True
            if isinstance(res, Mapping):
                pmeta = res.get("pipeline_meta")
                freshness_info = res.get("git_freshness") or (
                    pmeta.get("git_freshness") if isinstance(pmeta, Mapping) else None
                )
                if freshness_info:
                    spawn_payload["git_freshness"] = freshness_info
            ledger.record_event("proactive_spawn", spawn_payload)
            lane_id = str((res or {}).get("lane_id") or "") if isinstance(res, Mapping) else ""
            ledger.resolve_proactive_proposals(
                dedupe_key=cand.dedupe_key(),
                status="spawned",
                lane_id=lane_id,
                now=ref_now,
            )
            ledger.resolve_alerts(
                dedupe_key=cand.dedupe_key(),
                issue_id=cand.issue_id,
                repo=cand.repo,
                resolved_by="proactive_spawn",
                now=ref_now,
            )
            spawn_entry: dict[str, Any] = {
                "issue_id": cand.issue_id,
                "repo": cand.repo,
                "machine": target_machine or "local",
                "execution_mode": plan.execution_mode,
                "result": res,
            }
            if beads_sync_retried:
                spawn_entry["beads_sync_retried"] = True
            spawned.append(spawn_entry)
        except Exception as exc:
            errors.append(f"spawn {cand.dedupe_key()}: {exc}")
            if not dry_run:
                ledger.record_event(
                    "proactive_spawn_failed",
                    {
                        "dedupe_key": cand.dedupe_key(),
                        "issue_id": cand.issue_id,
                        "repo": cand.repo,
                        "machine": target_machine or "local",
                        "execution_mode": plan.execution_mode,
                        "error": str(exc),
                    },
                )

    proposed: list[dict[str, Any]] = []
    if plan.proposals or plan.release_alerts:
        enriched_proposals: list[dict[str, Any]] = []
        for prop in plan.proposals:
            prop_dict = prop.to_dict()
            rec_model = "Gemini Helium (Low)"
            rec_reason = "default_helium_low"
            if subagent_tier_fn is not None:
                try:
                    tier_info = subagent_tier_fn(prop) or {}
                    rec_model = str(tier_info.get("subagent_model") or "Gemini Helium (Low)")
                    rec_reason = str(tier_info.get("reason") or rec_reason)
                except Exception:
                    rec_model = "Gemini Helium (Low)"
                    rec_reason = "tier_error_fallback"
            prop_dict["recommended_subagent_model"] = rec_model
            prop_dict["subagent_tier_reason"] = rec_reason
            enriched_proposals.append(prop_dict)
        digest_id = f"digest-{uuid.uuid4().hex[:12]}"
        item_keys = [prop.dedupe_key() for prop in plan.proposals] + [
            str(
                alert.get("dedupe_key")
                or alert.get("triage_issue_id")
                or alert.get("raw_release_id")
                or alert.get("release_id")
                or ""
            )
            for alert in plan.release_alerts
        ]
        item_keys = [k for k in item_keys if k]
        digest = {
            "event": "PROACTIVE_DIGEST",
            "digest_id": digest_id,
            "execution_mode": plan.execution_mode,
            "online_workers": list(plan.online_workers),
            "host_capable": plan.host_capable,
            "host_block_reasons": list(plan.host_block_reasons),
            "skipped_incapable": list(combined_skipped_incapable),
            "admission_skipped": list(admission_skipped),
            "active_lanes": plan.active_lanes,
            "available_slots": plan.available_slots,
            "proposals": enriched_proposals,
            "release_alerts": list(plan.release_alerts),
            "spawned": spawned,
        }
        delivered = False
        queued = False
        notify_target = ""
        if not dry_run and notify_agent_fn is not None:
            if ledger is not None:
                ledger.record_event(
                    kind="proactive_digest_dispatched",
                    lane_id="",
                    payload={
                        "digest_id": digest_id,
                        "boot_id": _read_boot_id(),
                        "item_keys": item_keys,
                        "count": len(item_keys),
                        "dispatched_at": ref_now,
                    },
                )
            try:
                raw_notify = notify_agent_fn(f"PROACTIVE_DIGEST {json.dumps(digest, ensure_ascii=False, sort_keys=True)}")
                if isinstance(raw_notify, Mapping):
                    delivered = bool(raw_notify.get("delivered"))
                    queued = bool(raw_notify.get("queued"))
                    notify_target = str(raw_notify.get("target") or "")
                else:
                    delivered = bool(raw_notify)
                    notify_target = "proactive" if delivered else "none"
            except Exception as exc:
                errors.append(f"notify proactive agent: {exc}")
                notify_target = "none"
        should_open_alert = (
            not dry_run
            and notify_agent_fn is not None
            and (
                notify_target == "ceo"
                or (not delivered and not (persistent_queue and queued and notify_target == "proactive"))
            )
        )
        alert_source = "proactive_fallback" if notify_target == "ceo" else "proactive_undelivered"
        alert_reason = (
            "Proactive coordinator unavailable; digest fell back to CEO chat."
            if notify_target == "ceo"
            else "Proactive digest could not be delivered to any coordinator pane."
        )

        for prop, prop_dict in zip(plan.proposals, enriched_proposals):
            proposed.append(prop_dict)
            if not dry_run:
                dkey = prop.dedupe_key()
                ledger.upsert_proactive_proposal(
                    dedupe_key=dkey,
                    kind="bead",
                    issue_id=prop.issue_id,
                    title=prop.title,
                    priority=prop.priority,
                    repo=prop.repo,
                    repo_path=prop.repo_path,
                    machine=prop.machine,
                    recommended_model=prop_dict["recommended_subagent_model"],
                    tier_reason=prop_dict["subagent_tier_reason"],
                    status="pending",
                    delivered=delivered,
                    fallback_target=notify_target,
                    meta={"labels": list(prop.labels)},
                    now=ref_now,
                )
                if should_open_alert:
                    _open_proposal_alert(
                        ledger,
                        dedupe_key=dkey,
                        issue_id=prop.issue_id,
                        repo=prop.repo,
                        repo_path=prop.repo_path,
                        machine=prop.machine,
                        title=prop.title,
                        priority=prop.priority,
                        source=alert_source,
                        reason_line=alert_reason,
                        now=ref_now,
                    )
                ledger.record_event(
                    "proactive_proposal",
                    {
                        "dedupe_key": dkey,
                        "issue_id": prop.issue_id,
                        "repo": prop.repo,
                        "machine": prop.machine or "local",
                        "recommended_subagent_model": prop_dict["recommended_subagent_model"],
                        "delivered": delivered,
                        "target": notify_target,
                    },
                )
        if not dry_run:
            for alert in plan.release_alerts:
                dkey = str(alert.get("dedupe_key") or "")
                triage_issue_id = str(alert.get("triage_issue_id") or "")
                repo_name = str(alert.get("repo_name") or "")
                repo_root = str(alert.get("repo_root") or "")
                rel_machine = str(alert.get("machine") or "")
                rel_status = str(alert.get("status") or "")
                sha8 = str(alert.get("commit_sha") or "")[:8]
                rel_title = f"{rel_status}: {repo_name} ({sha8 or alert.get('raw_release_id') or 'release'})"
                if dkey and triage_issue_id:
                    ledger.upsert_proactive_proposal(
                        dedupe_key=dkey,
                        kind="release_alert",
                        issue_id=triage_issue_id,
                        title=rel_title,
                        priority=1,
                        repo=repo_name,
                        repo_path=repo_root,
                        machine=rel_machine,
                        status="pending",
                        delivered=delivered,
                        fallback_target=notify_target,
                        meta={"release_id": str(alert.get("raw_release_id") or alert.get("release_id") or ""), "status": rel_status},
                        now=ref_now,
                    )
                    if should_open_alert:
                        _open_proposal_alert(
                            ledger,
                            dedupe_key=dkey,
                            issue_id=triage_issue_id,
                            repo=repo_name,
                            repo_path=repo_root,
                            machine=rel_machine,
                            title=rel_title,
                            priority=1,
                            source=alert_source,
                            reason_line=alert_reason,
                            now=ref_now,
                        )
                ledger.record_event(
                    "proactive_release_alert",
                    {
                        "dedupe_key": dkey,
                        "release_id": str(alert.get("raw_release_id") or alert.get("release_id") or ""),
                        "triage_issue_id": triage_issue_id,
                        "repo": repo_name,
                        "repo_slug": str(alert.get("repo_slug") or ""),
                        "commit_sha": str(alert.get("commit_sha") or ""),
                        "status": rel_status,
                        "machine": rel_machine or "local",
                        "delivered": delivered,
                        "target": notify_target,
                    },
                )

    return {
        "skipped": False,
        "execution_mode": plan.execution_mode,
        "online_workers": list(plan.online_workers),
        "host_capable": plan.host_capable,
        "host_block_reasons": list(plan.host_block_reasons),
        "skipped_incapable": combined_skipped_incapable,
        "admission_skipped": admission_skipped,
        "active_lanes": plan.active_lanes,
        "available_slots": plan.available_slots,
        "spawned": spawned,
        "fast_pathed": fast_pathed,
        "proposed": proposed,
        "release_alerts": list(plan.release_alerts),
        "errors": errors,
    }


def _read_boot_id() -> str:
    try:
        raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if raw:
            return raw
    except OSError:
        pass
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                parts = line.split()
                if len(parts) >= 2 and parts[1].strip():
                    return f"btime-{parts[1].strip()}"
    except OSError:
        pass
    return ""


def reconcile_interrupted_proactive_digests(
    ledger: FactoryLedger,
    *,
    current_boot_id: str | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Identify and abort in-flight proactive digests from prior boots."""
    cur_boot_id = str(current_boot_id or "").strip() or _read_boot_id()
    ts = float(now if now is not None else time.time())
    if not cur_boot_id:
        return {
            "current_boot_id": "",
            "interrupted_digests": [],
            "aborted_count": 0,
            "dry_run": dry_run,
        }
    dispatched_events = ledger.list_events(kind="proactive_digest_dispatched")
    completed_events = ledger.list_events(kind="proactive_digest_completed")
    aborted_events = ledger.list_events(kind="proactive_digest_aborted")
    settled_ids: set[str] = set()
    for ev in completed_events:
        did = str((ev.payload or {}).get("digest_id") or "").strip()
        if did:
            settled_ids.add(did)
    for ev in aborted_events:
        did = str((ev.payload or {}).get("digest_id") or "").strip()
        if did:
            settled_ids.add(did)
    interrupted: list[dict[str, Any]] = []
    for ev in dispatched_events:
        payload = ev.payload or {}
        did = str(payload.get("digest_id") or "").strip()
        origin_boot_id = str(payload.get("boot_id") or "").strip()
        if not did or did in settled_ids or not origin_boot_id or origin_boot_id == cur_boot_id:
            continue
        settled_ids.add(did)
        raw_keys = payload.get("item_keys")
        item_keys = [str(k) for k in raw_keys if k] if isinstance(raw_keys, list) else []
        entry: dict[str, Any] = {
            "digest_id": did,
            "origin_boot_id": origin_boot_id,
            "recovered_on_boot_id": cur_boot_id,
            "item_keys": item_keys,
            "aborted_at": ts,
        }
        interrupted.append(entry)
        if not dry_run:
            ledger.record_event(
                kind="proactive_digest_aborted",
                lane_id="",
                payload=entry,
            )
    return {
        "current_boot_id": cur_boot_id,
        "interrupted_digests": interrupted,
        "aborted_count": len(interrupted),
        "dry_run": dry_run,
    }
