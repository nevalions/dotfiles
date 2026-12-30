"""Read-only Kubernetes alert, CVE lever, and Forgejo Renovate PR watcher for Factory HQ.

Produces deduplicated Beads and routes safe mechanical updates (starting with
strict-merge2 Renovate PRs) to Proactive via the configured `auto_spawn_label`,
while escalating critical cluster/infra/data alerts to the human operator.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from .alert_reader_kubeconfig import inspect_kubeconfig_token_expiry
from .beads import (
    BeadDetail,
    BeadIssue,
    _repo_bd_lock,
    close_bead,
    create_bead,
    get_bead_detail,
    iter_code_repo_candidates,
    list_closed_beads,
    list_open_beads,
    normalize_issue_title_key,
    parse_iso_timestamp,
    select_semantic_dedupe_candidates,
)
from .forgejo_pr import (
    ForgejoAPIError,
    ForgejoClient,
    load_forgejo_token,
    parse_forgejo_remote,
)
from .jev_questions import FactoryJevRouter
from .kube_env import build_kubectl_env
from .ledger import FactoryLedger, KubeWatchItem, LaneRecord
from .llm_router import FlashRouter, load_flash_providers_from_config
from .proactive import DEFAULT_AUTO_SPAWN_LABEL, TERMINAL_LANE_STATUSES, canonical_dedupe_key
from .releases import load_deploy_targets_config

VALID_KUBE_WATCH_MODES: frozenset[str] = frozenset({"propose", "propose_and_renovate", "auto_safe"})

DEFAULT_ALERT_POLL_S = 300.0
DEFAULT_RENOVATE_POLL_S = 600.0
DEFAULT_CVE_POLL_S = 21600.0
DEFAULT_CVE_CLOSED_COOLDOWN_S = 7 * 86400.0
DEFAULT_FLAP_WINDOW_S = 7 * 86400.0
DEFAULT_FLAP_COOLDOWN_S = 86400.0
DEFAULT_FLAP_THRESHOLD = 2
VALID_FLAP_ACTIONS: tuple[str, ...] = ("suppress", "downgrade_propose")
DEFAULT_FLAP_ACTION = "suppress"
MAX_RECURRENCE_HISTORY_ENTRIES = 50
_RECURRENCE_OUTCOME_PRIORITY: dict[str, int] = {
    "operator_skipped": 6,
    "prerequisite_parked": 5,
    "manual_decision_snoozed": 4,
    "cancelled": 3,
    "auto_closed": 2,
    "closed": 1,
}
_TEMPORARY_AUTO_ADMISSION_CATEGORIES: frozenset[str] = frozenset({
    "blocked_by_dependency",
    "duplicate_kube_alert",
})
_NEGATED_SKIP_RE = re.compile(
    r"\b(?:do[\s-]+not|don't|never|no|not)[\s-]+(?:skip|dismiss|ignore|snooze|suppress)\b",
    re.IGNORECASE,
)
_OPERATOR_SKIP_RE = re.compile(
    r"\b(?:skip|skipped|dismiss|dismissed|ignore|ignored|snooze|snoozed|"
    r"suppress|suppressed|wontfix|won['’]?t[\s-]+fix|"
    r"(?:do[\s-]+not|don't)[\s-]+(?:spawn|fix|refile))\b",
    re.IGNORECASE,
)
_KUBE_WATCH_PREFIX_RE = re.compile(r"^\s*\[kube-watch\]\s*", re.IGNORECASE)
DEFAULT_RENOVATE_CACHE_MAX_ENTRIES = 256
DEFAULT_RENOVATE_STATUS_PENDING_TTL_S = 120.0
DEFAULT_RENOVATE_STATUS_TERMINAL_TTL_S = 900.0
_TERMINAL_COMMIT_STATUS_STATES: frozenset[str] = frozenset({"success", "failure", "error", "skipped"})
DEFAULT_KUBECTL_TIMEOUT = "10s"
DEFAULT_ALERTMANAGER_NAMESPACE = "monitoring"
DEFAULT_ALERTMANAGER_SERVICE = "http:kube-prometheus-stack-alertmanager:9093"

DEFAULT_IGNORED_ALERTS: tuple[str, ...] = (
    "Watchdog",
    "InfoInhibitor",
    "CPUThrottlingHigh",
)

DEFAULT_CRITICAL_HUMAN_ALERTS: tuple[str, ...] = (
    "NodeDown",
    "CoreDNSAllDown",
    "CoreDNSDown",
    "FlannelInterfaceDown",
    "FlannelPodNotRunning",
    "SmartDeviceUnhealthy",
    "SmartAtaAttributeFailing",
    "PersistentVolumeAbnormal",
    "CertManagerCertExpiryCritical",
    "CertManagerCertNotReady",
    "etcdNoLeader",
    "etcdMembersDown",
    "TraefikDown",
)

DEFAULT_RENOVATE_SAFE_PATHS: tuple[str, ...] = (
    ".forgejo/workflows/*.yml",
    ".forgejo/workflows/*.yaml",
    "_shared/versions",
    "db-backup/kustomization.yaml",
    "llm/image/security-requirements.txt",
    "jellyfin/main/kustomization.yaml",
    "yt-downloader/main/kustomization.yaml",
    "lenobl-announces/main/kustomization.yaml",
    "*/overlays/*/kustomization.yaml",
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
    "requirements-*.txt",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.mod",
    "go.sum",
)

DEFAULT_RENOVATE_BLOCKED_PATHS: tuple[str, ...] = (
    "*.enc.yaml",
    "*secret*",
    "*rbac*",
    "*clusterrole*",
    "gateway/*",
    "docker/db-prod/*",
    "authelia/*",
    "harbor/init/cve-waivers/*",
    "clusters/*/infrastructure/monitoring.yaml",
    "clusters/*/infrastructure/traefik*.yaml",
    "clusters/*/infrastructure/cert-manager*.yaml",
    "clusters/*/infrastructure/harbor*.yaml",
    "clusters/*/infrastructure/forgejo*.yaml",
)

_VERSION_ALERT_RE = re.compile(
    r".*(Outdated|LineAvailable|VersionCheckFailing|EOLApproaching|EndOfLife)$"
)
_PVC_USAGE_ALERT_RE = re.compile(
    r"^(?:.*PVCUsageHigh|.*PVCWillFillIn\d+h|.*PersistentVolumeFillingUp|.*PersistentVolumeUsage.*)$",
    re.IGNORECASE,
)
_CRONJOB_POD_SUFFIX_RE = re.compile(r"-\d{7,10}(?:-[a-z0-9]{5})?$")
_DEPLOY_RS_POD_SUFFIX_RE = re.compile(r"-(?=[a-z0-9]*\d)[a-z0-9]{8,10}-[a-z0-9]{5}$")
_CVE_ALERT_RE = re.compile(
    r"^(Harbor.*Vulnerabilit|CriticalVulnerabilities|HighVulnerabilityCount)"
)
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")
_TO_VERSION_RE = re.compile(
    r"(?:from\s+)?v?(\d+\.\d+(?:\.(?:\d+|x))?)\s*(?:->|→|to)\s*v?(\d+\.\d+(?:\.(?:\d+|x))?)",
    re.IGNORECASE,
)
_DUPLICATE_OF_RE = re.compile(r"\bduplicate_of:([A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE)
_WIP_PREFIX_RE = re.compile(r"^\s*(?:wip|draft)(?:\s*:|\s+)", re.IGNORECASE)
_DIGEST_RE = re.compile(r"\bdigest\b|sha256:[0-9a-f]{12,}", re.IGNORECASE)


def default_kube_watch_config_path() -> Path:
    env_path = os.environ.get("FACTORY_KUBE_WATCH_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "kube-watch.json"


@dataclass(frozen=True)
class RenovateRepoTarget:
    """Forgejo repository monitored for open Renovate pull requests."""

    repo: str
    local_path: str
    api_base: str = "https://git.butakov.su/api/v1"
    default_branch: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "local_path": self.local_path,
            "api_base": self.api_base,
            "default_branch": self.default_branch,
        }


@dataclass(frozen=True)
class AlertmanagerClusterAuth:
    """Optional per-cluster Alertmanager kubeconfig/context override."""

    kubeconfig: str = ""
    context: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.kubeconfig:
            out["kubeconfig"] = self.kubeconfig
        if self.context:
            out["context"] = self.context
        if self.error:
            out["error"] = self.error
        return out


@dataclass(frozen=True)
class KubeWatchConfig:
    """Standing configuration for Kubernetes alerts, CVE triage, and Renovate PR watching."""

    enabled: bool = False
    paused: bool = False
    mode: str = "propose"
    auto_spawn_label: str = DEFAULT_AUTO_SPAWN_LABEL
    kube_repo: str = "~/code/kube-lvl47"
    clusters: tuple[str, ...] = ("bay", "vas")
    alertmanager_namespace: str = DEFAULT_ALERTMANAGER_NAMESPACE
    alertmanager_service: str = DEFAULT_ALERTMANAGER_SERVICE
    alert_poll_interval_s: float = DEFAULT_ALERT_POLL_S
    renovate_poll_interval_s: float = DEFAULT_RENOVATE_POLL_S
    cve_poll_interval_s: float = DEFAULT_CVE_POLL_S
    cve_closed_cooldown_s: float = DEFAULT_CVE_CLOSED_COOLDOWN_S
    flap_window_s: float = DEFAULT_FLAP_WINDOW_S
    flap_cooldown_s: float = DEFAULT_FLAP_COOLDOWN_S
    flap_threshold: int = DEFAULT_FLAP_THRESHOLD
    flap_action: str = DEFAULT_FLAP_ACTION
    watch_alerts: bool = True
    watch_renovate: bool = True
    watch_cves: bool = True
    ignored_alerts: tuple[str, ...] = DEFAULT_IGNORED_ALERTS
    critical_human_alerts: tuple[str, ...] = DEFAULT_CRITICAL_HUMAN_ALERTS
    renovate_repos: tuple[RenovateRepoTarget, ...] = ()
    renovate_safe_paths: tuple[str, ...] = DEFAULT_RENOVATE_SAFE_PATHS
    renovate_blocked_paths: tuple[str, ...] = DEFAULT_RENOVATE_BLOCKED_PATHS
    use_jev: bool = True
    use_flash: bool = True
    max_beads_per_tick: int = 5
    sync_dolt: bool = True
    auto_close_resolved_alerts: bool = False
    flash_providers: tuple[dict[str, Any], ...] = ()
    alertmanager_clusters: dict[str, AlertmanagerClusterAuth] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "paused": self.paused,
            "mode": self.mode,
            "auto_spawn_label": self.auto_spawn_label,
            "kube_repo": self.kube_repo,
            "clusters": list(self.clusters),
            "alertmanager_namespace": self.alertmanager_namespace,
            "alertmanager_service": self.alertmanager_service,
            "alert_poll_interval_s": self.alert_poll_interval_s,
            "renovate_poll_interval_s": self.renovate_poll_interval_s,
            "cve_poll_interval_s": self.cve_poll_interval_s,
            "cve_closed_cooldown_s": self.cve_closed_cooldown_s,
            "flap_window_s": self.flap_window_s,
            "flap_cooldown_s": self.flap_cooldown_s,
            "flap_threshold": self.flap_threshold,
            "flap_action": self.flap_action,
            "watch_alerts": self.watch_alerts,
            "watch_renovate": self.watch_renovate,
            "watch_cves": self.watch_cves,
            "ignored_alerts": list(self.ignored_alerts),
            "critical_human_alerts": list(self.critical_human_alerts),
            "renovate_repos": [r.to_dict() for r in self.renovate_repos],
            "renovate_safe_paths": list(self.renovate_safe_paths),
            "renovate_blocked_paths": list(self.renovate_blocked_paths),
            "use_jev": self.use_jev,
            "use_flash": self.use_flash,
            "max_beads_per_tick": self.max_beads_per_tick,
            "sync_dolt": self.sync_dolt,
            "auto_close_resolved_alerts": self.auto_close_resolved_alerts,
            "flash_providers": list(self.flash_providers),
            "alertmanager_clusters": {k: v.to_dict() for k, v in self.alertmanager_clusters.items()},
        }


def _norm_str_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return default
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def _parse_renovate_repos(raw: Any) -> tuple[RenovateRepoTarget, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[RenovateRepoTarget] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        repo = str(item.get("repo") or "").strip().strip("/")
        local_path = str(item.get("local_path") or item.get("path") or "").strip()
        if not repo or not local_path or repo in seen:
            continue
        seen.add(repo)
        out.append(
            RenovateRepoTarget(
                repo=repo,
                local_path=local_path,
                api_base=str(item.get("api_base") or "https://git.butakov.su/api/v1").strip().rstrip("/"),
                default_branch=str(item.get("default_branch") or "").strip(),
            )
        )
    return tuple(out)


def discover_default_renovate_repos(
    *,
    kube_repo: Path | None = None,
    code_dir: Path | None = None,
) -> tuple[RenovateRepoTarget, ...]:
    """Discover `kube-lvl47` and locally cloned `deploy-targets.json` repos with Forgejo remotes."""
    resolved_kube, targets, _ = load_deploy_targets_config(kube_repo_override=kube_repo)
    base_code = (code_dir or (Path.home() / "code")).expanduser()
    candidates: list[Path] = [resolved_kube]
    code_candidates = iter_code_repo_candidates(base_code)
    for repo_name in sorted(targets.keys()):
        direct = base_code / repo_name
        if direct.is_dir():
            candidates.append(direct)
        else:
            candidates.extend(c for c in code_candidates if c.name == repo_name)

    found: list[RenovateRepoTarget] = []
    seen: set[str] = set()
    for path in candidates:
        if not path.is_dir():
            continue
        try:
            proc = subprocess.run(
                ["git", "-C", str(path), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            api_base, slug = parse_forgejo_remote(proc.stdout.strip())
        except RuntimeError:
            continue
        if slug in seen:
            continue
        seen.add(slug)
        found.append(
            RenovateRepoTarget(
                repo=slug,
                local_path=str(path.resolve()),
                api_base=api_base,
            )
        )
    return tuple(found)


def _parse_alertmanager_clusters(
    raw: Any,
    clusters: Sequence[str],
) -> dict[str, AlertmanagerClusterAuth]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        return {
            c: AlertmanagerClusterAuth(error="alertmanager_clusters_must_be_object")
            for c in clusters
            if c
        }
    out: dict[str, AlertmanagerClusterAuth] = {}
    for raw_key, val in raw.items():
        cluster_key = str(raw_key or "").strip()
        if not cluster_key:
            continue
        if not isinstance(val, Mapping):
            out[cluster_key] = AlertmanagerClusterAuth(error="entry_must_be_object")
            continue
        kc_raw = val.get("kubeconfig")
        ctx_raw = val.get("context")
        if kc_raw is not None and not isinstance(kc_raw, str):
            out[cluster_key] = AlertmanagerClusterAuth(error="invalid_kubeconfig_type")
            continue
        if ctx_raw is not None and not isinstance(ctx_raw, str):
            out[cluster_key] = AlertmanagerClusterAuth(error="invalid_context_type")
            continue
        kc = (kc_raw or "").strip()
        ctx = (ctx_raw or "").strip()
        if not kc and not ctx:
            out[cluster_key] = AlertmanagerClusterAuth(error="empty_override")
            continue
        if "kubeconfig" in val and not kc:
            out[cluster_key] = AlertmanagerClusterAuth(error="empty_kubeconfig")
            continue
        if "context" in val and not ctx:
            out[cluster_key] = AlertmanagerClusterAuth(error="empty_context")
            continue
        if kc and ("\x00" in kc or "\n" in kc or "\r" in kc):
            out[cluster_key] = AlertmanagerClusterAuth(error="invalid_kubeconfig_path")
            continue
        if ctx and not _SAFE_KUBE_IDENT_RE.match(ctx):
            out[cluster_key] = AlertmanagerClusterAuth(error="invalid_context_name")
            continue
        out[cluster_key] = AlertmanagerClusterAuth(kubeconfig=kc, context=ctx)
    return out


def load_kube_watch_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> KubeWatchConfig:
    """Load `kube-watch.json` with environment kill-switch overrides."""
    active_env = os.environ if env is None else env
    path = Path(config_path).expanduser() if config_path is not None else default_kube_watch_config_path()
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
    env_paused = active_env.get("FACTORY_KUBE_WATCH_PAUSED", "").strip().lower()
    if env_paused in ("1", "true", "yes", "on"):
        paused = True
    elif env_paused in ("0", "false", "no", "off"):
        paused = False

    raw_mode = active_env.get("FACTORY_KUBE_WATCH_MODE", "").strip().lower() or str(data.get("mode") or "propose").strip().lower()
    mode = raw_mode if raw_mode in VALID_KUBE_WATCH_MODES else "propose"

    def _flt(key: str, default: float, min_v: float) -> float:
        try:
            return max(min_v, float(data.get(key, default)))
        except (TypeError, ValueError):
            return default

    try:
        max_beads = max(0, int(data.get("max_beads_per_tick", 5)))
    except (TypeError, ValueError):
        max_beads = 5

    try:
        flap_threshold = max(1, int(data.get("flap_threshold", DEFAULT_FLAP_THRESHOLD)))
    except (TypeError, ValueError):
        flap_threshold = DEFAULT_FLAP_THRESHOLD

    raw_flap_action = str(data.get("flap_action") or DEFAULT_FLAP_ACTION).strip().lower()
    flap_action = raw_flap_action if raw_flap_action in VALID_FLAP_ACTIONS else DEFAULT_FLAP_ACTION

    raw_fp = data.get("flash_providers")
    flash_providers = tuple(dict(x) for x in raw_fp if isinstance(x, Mapping)) if isinstance(raw_fp, list) else ()
    clusters = _norm_str_tuple(data.get("clusters"), ("bay", "vas"))
    alertmanager_clusters = _parse_alertmanager_clusters(data.get("alertmanager_clusters"), clusters)

    return KubeWatchConfig(
        enabled=enabled,
        paused=paused,
        mode=mode,
        auto_spawn_label=str(data.get("auto_spawn_label") or DEFAULT_AUTO_SPAWN_LABEL).strip() or DEFAULT_AUTO_SPAWN_LABEL,
        kube_repo=str(data.get("kube_repo") or "~/code/kube-lvl47").strip() or "~/code/kube-lvl47",
        clusters=clusters,
        alertmanager_namespace=str(data.get("alertmanager_namespace") or DEFAULT_ALERTMANAGER_NAMESPACE).strip() or DEFAULT_ALERTMANAGER_NAMESPACE,
        alertmanager_service=str(data.get("alertmanager_service") or DEFAULT_ALERTMANAGER_SERVICE).strip() or DEFAULT_ALERTMANAGER_SERVICE,
        alert_poll_interval_s=_flt("alert_poll_interval_s", DEFAULT_ALERT_POLL_S, 30.0),
        renovate_poll_interval_s=_flt("renovate_poll_interval_s", DEFAULT_RENOVATE_POLL_S, 60.0),
        cve_poll_interval_s=_flt("cve_poll_interval_s", DEFAULT_CVE_POLL_S, 300.0),
        cve_closed_cooldown_s=_flt("cve_closed_cooldown_s", DEFAULT_CVE_CLOSED_COOLDOWN_S, 0.0),
        flap_window_s=_flt("flap_window_s", DEFAULT_FLAP_WINDOW_S, 0.0),
        flap_cooldown_s=_flt("flap_cooldown_s", DEFAULT_FLAP_COOLDOWN_S, 0.0),
        flap_threshold=flap_threshold,
        flap_action=flap_action,
        watch_alerts=bool(data.get("watch_alerts", True)),
        watch_renovate=bool(data.get("watch_renovate", True)),
        watch_cves=bool(data.get("watch_cves", True)),
        ignored_alerts=_norm_str_tuple(data.get("ignored_alerts"), DEFAULT_IGNORED_ALERTS),
        critical_human_alerts=_norm_str_tuple(data.get("critical_human_alerts"), DEFAULT_CRITICAL_HUMAN_ALERTS),
        renovate_repos=_parse_renovate_repos(data.get("renovate_repos")),
        renovate_safe_paths=_norm_str_tuple(data.get("renovate_safe_paths"), DEFAULT_RENOVATE_SAFE_PATHS),
        renovate_blocked_paths=_norm_str_tuple(data.get("renovate_blocked_paths"), DEFAULT_RENOVATE_BLOCKED_PATHS),
        use_jev=bool(data.get("use_jev", True)),
        use_flash=bool(data.get("use_flash", True)),
        max_beads_per_tick=max_beads,
        sync_dolt=bool(data.get("sync_dolt", True)),
        auto_close_resolved_alerts=bool(data.get("auto_close_resolved_alerts", False)),
        flash_providers=flash_providers,
        alertmanager_clusters=alertmanager_clusters,
    )


def save_kube_watch_config(cfg: KubeWatchConfig, config_path: Path | None = None) -> Path:
    """Atomically write `kube-watch.json`."""
    path = Path(config_path).expanduser() if config_path is not None else default_kube_watch_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


@dataclass(frozen=True)
class WatchSignal:
    """Normalized signal collected from Alertmanager, CVE triage, or Forgejo Renovate."""

    fingerprint: str
    source_type: str  # "alertmanager" | "version_freshness" | "cve_lever" | "renovate_pr"
    cluster: str
    repo_name: str
    repo_root: str
    title: str
    summary: str
    severity: str  # "critical" | "warning" | "info"
    priority: int  # 0..3
    pr_number: int | None = None
    head_sha: str = ""
    base_sha: str = ""
    policy_allowlisted: bool = False
    force_human: bool = False
    deterministic_action: str = "propose"  # "auto_spawn" | "auto_spawn_renovate" | "propose" | "escalate_human"
    reason: str = ""
    labels: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_cmd_runner(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 20.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=dict(env) if env is not None else None,
    )


def _repo_head_short(repo_root: str) -> str:
    """Return the first 8 chars of the repo HEAD SHA, best-effort ('' on failure)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()[:8]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _alert_target_label(labels: Mapping[str, Any]) -> str:
    for key in ("app", "deployment", "statefulset", "daemonset", "cronjob", "job_name", "pod", "persistentvolumeclaim", "node", "instance"):
        val = str(labels.get(key) or "").strip()
        if val:
            return val
    return "cluster"


def normalize_k8s_ephemeral_target(target: str) -> str:
    """Strip ephemeral Kubernetes CronJob/Job/ReplicaSet pod suffixes to a stable workload name."""
    raw = (target or "").strip().lower()
    if not raw or ":" in raw:
        return raw
    stripped = _CRONJOB_POD_SUFFIX_RE.sub("", raw)
    if stripped != raw and stripped:
        return stripped
    stripped = _DEPLOY_RS_POD_SUFFIX_RE.sub("", raw)
    if stripped != raw and stripped:
        return stripped
    return raw


def canonical_alert_condition_key(
    *,
    cluster: str = "",
    alertname: str = "",
    namespace: str = "",
    target: str = "",
    source_type: str = "",
    title: str = "",
    summary: str = "",
    labels: Mapping[str, Any] | None = None,
) -> str:
    """Return a canonical condition key collapsing overlapping Alertmanager rules for the same resource/upgrade."""
    c_low = (cluster or "").strip().lower()
    aname = (alertname or "").strip()
    ns_low = (namespace or "cluster").strip().lower()
    lbls = labels or {}
    pvc = str(lbls.get("persistentvolumeclaim") or "").strip().lower()
    tgt_low = (pvc or target or "").strip().lower()

    if aname and _PVC_USAGE_ALERT_RE.match(aname) and tgt_low:
        return f"pvc_usage:{c_low}:{ns_low}:{tgt_low}"

    if source_type == "version_freshness" or (aname and _VERSION_ALERT_RE.match(aname)):
        raw_app = str(lbls.get("app") or target or "").strip().lower()
        app_norm = re.sub(r"[^a-z0-9]+", "", raw_app)
        m_ver = _TO_VERSION_RE.search(f"{title} {summary}")
        ver_key = f"{m_ver.group(1).lower()}->{m_ver.group(2).lower()}" if m_ver else ""
        if app_norm and ver_key:
            return f"version_freshness:{c_low}:{app_norm}:{ver_key}"
        if app_norm:
            return f"version_freshness:{c_low}:{app_norm}"

    if aname and tgt_low:
        norm_target = normalize_k8s_ephemeral_target(tgt_low)
        if norm_target and norm_target != tgt_low:
            return f"alert_workload:{c_low}:{aname.lower()}:{ns_low}:{norm_target}"
    return ""


_CVE_MINOR_BRANCH_RE = re.compile(r"^(?:(\d+):)?[vV]?(\d+)\.(\d+)(?:$|[.\-+~_a-zA-Z])")
_CVE_EPOCH_RE = re.compile(r"^(\d+):(.*)$")
_CVE_PRERELEASE_SUFFIX_RE = re.compile(r"^(?:alpha|beta|rc|pre|dev)(?:$|[.\-+~_0-9])", re.IGNORECASE)
_CVE_ALNUM_TOKEN_RE = re.compile(r"\d+|[a-zA-Z]+")
_CVE_DIGEST_SUFFIX_RE = re.compile(r"@[a-z0-9]+:[0-9a-fA-F]+$")
_CLEAN_IMAGE_LINE_RE = re.compile(r"(?:\b0\s*c\s*/\s*0\s*h\b|\balready\s+clean\b)", re.IGNORECASE)
_IMAGES_HEADER_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:affected\s+)?images?\s*:\s*(.*)$", re.IGNORECASE)
_PATH_IMAGE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9:/._-])"
    r"(?:[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?/)*"
    r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*:"
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:@sha256:[0-9a-fA-F]+)?"
)
_BACKTICK_IMAGE_REF_RE = re.compile(
    r"`([A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*(?:@sha256:[0-9a-fA-F]+)?)`"
)
_CVE_LEVER_FP_RE = re.compile(r"\bkube-cve-lever:([A-Za-z0-9._+-]+):([^\s`'\"),;]+)", re.IGNORECASE)
_CVE_LEVER_TITLE_RE = re.compile(
    r"\[cve-lever\]\s+Bump\s+([A-Za-z0-9._+-]+)\s*(?:->|→)\s*([^\s(`'\"),;]+)",
    re.IGNORECASE,
)
_NON_IMAGE_REF_PREFIXES: tuple[str, ...] = (
    "kube-cve-lever:",
    "kube-cve-",
    "kube-alert:",
    "renovate:",
    "cve_lever:",
    "cve-lever:",
    "duplicate_of:",
    "sha256:",
    "http:",
    "https:",
    "ftp:",
    "source:",
    "fingerprint:",
    "cluster:",
    "triage:",
)


def cve_version_minor_branch(version: str) -> str:
    raw = str(version or "").strip()
    if not raw:
        return ""
    m = _CVE_MINOR_BRANCH_RE.match(raw)
    if m:
        epoch, major, minor = m.group(1), m.group(2), m.group(3)
        return f"{epoch}:{major}.{minor}" if epoch is not None else f"{major}.{minor}"
    return raw.lower()


def _tokenize_version_part(text: str) -> tuple[tuple[int, int, str], ...]:
    tokens: list[tuple[int, int, str]] = []
    for tok in _CVE_ALNUM_TOKEN_RE.findall(text):
        if tok.isdigit():
            tokens.append((1, int(tok), ""))
        else:
            tokens.append((0, 0, tok.lower()))
    return tuple(tokens)


def cve_version_sort_key(
    version: str,
) -> tuple[
    int,
    tuple[tuple[tuple[int, int, str], ...], ...],
    int,
    tuple[tuple[int, int, str], ...],
    str,
]:
    raw = str(version or "").strip()
    epoch = 0
    rest = raw
    m_epoch = _CVE_EPOCH_RE.match(rest)
    if m_epoch:
        epoch = int(m_epoch.group(1))
        rest = m_epoch.group(2)
    if len(rest) >= 2 and rest[0] in ("v", "V") and rest[1].isdigit():
        rest = rest[1:]

    delim_pos = -1
    delim = ""
    for idx, ch in enumerate(rest):
        if ch in ("-", "~", "+"):
            delim_pos = idx
            delim = ch
            break
    if delim_pos >= 0:
        upstream = rest[:delim_pos]
        suffix = rest[delim_pos + 1 :]
    else:
        upstream = rest
        suffix = ""

    upstream_segments = tuple(
        _tokenize_version_part(seg) for seg in upstream.split(".") if seg
    )
    if not delim:
        suffix_rank = 1
    elif delim == "~":
        suffix_rank = 0
    elif delim == "-" and _CVE_PRERELEASE_SUFFIX_RE.match(suffix):
        suffix_rank = 0
    else:
        suffix_rank = 2
    suffix_tokens = _tokenize_version_part(suffix)
    return (epoch, upstream_segments, suffix_rank, suffix_tokens, raw)


def _normalize_cve_image_ref(raw: Any) -> str:
    if isinstance(raw, Mapping):
        val = raw.get("ref") or raw.get("image") or raw.get("name") or ""
    else:
        val = raw
    text = str(val or "").strip()
    text = text.strip("`'\"()[]{},;")
    text = text.strip()
    if not text:
        return ""
    text = _CVE_DIGEST_SUFFIX_RE.sub("", text)
    return text.lower()


def _cve_image_match_variants(raw: Any) -> set[str]:
    norm = _normalize_cve_image_ref(raw)
    if not norm:
        return set()
    variants = {norm}
    if "/" in norm:
        first, rest = norm.split("/", 1)
        if rest and ("." in first or ":" in first):
            variants.add(rest)
    return variants


def _is_probable_image_token(token: str, *, allow_simple_tag: bool) -> bool:
    norm = _normalize_cve_image_ref(token)
    if not norm:
        return False
    if "://" in norm:
        return False
    if any(norm.startswith(prefix) for prefix in _NON_IMAGE_REF_PREFIXES):
        return False
    if norm.endswith(":") or norm.endswith("/"):
        return False
    if re.search(r"\d{4}-\d{2}-\d{2}t\d{2}:", norm):
        return False
    if "/" in norm:
        return ":" in norm or allow_simple_tag
    if not allow_simple_tag or ":" not in norm:
        return False
    name_part, _, tag_part = norm.partition(":")
    if not name_part or not tag_part:
        return False
    if name_part.isdigit():
        return False
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2}z?)?", norm):
        return False
    return True


def _extract_bead_tracked_images(text: str) -> set[str]:
    variants: set[str] = set()
    for line in (text or "").splitlines():
        if _CLEAN_IMAGE_LINE_RE.search(line):
            continue
        m_hdr = _IMAGES_HEADER_RE.match(line)
        if m_hdr:
            tail = m_hdr.group(1)
            for raw_tok in re.split(r"[\s,;]+", tail):
                cleaned = raw_tok.strip("`'\"()[]{},;")
                if not cleaned:
                    continue
                if _is_probable_image_token(cleaned, allow_simple_tag=True):
                    variants.update(_cve_image_match_variants(cleaned))
        for m_path in _PATH_IMAGE_REF_RE.finditer(line):
            start = m_path.start()
            if start >= 3 and line[start - 3 : start] == "://":
                continue
            cand = m_path.group(0)
            if _is_probable_image_token(cand, allow_simple_tag=False):
                variants.update(_cve_image_match_variants(cand))
        for m_bt in _BACKTICK_IMAGE_REF_RE.finditer(line):
            cand = m_bt.group(1)
            if _is_probable_image_token(cand, allow_simple_tag=True):
                variants.update(_cve_image_match_variants(cand))
    return variants


def _is_canonical_cve_lever_bead(issue: BeadIssue, detail: BeadDetail | None = None) -> bool:
    if "[cve-lever]" in (issue.title or "").lower():
        return True
    if detail is not None:
        if any(str(lbl).strip().lower() == "cve-lever" for lbl in (detail.labels or ())):
            return True
        desc_low = (detail.description or "").lower()
    else:
        desc_low = (issue.description or "").lower()
    return "kube-cve-lever:" in desc_low or "source: cve_lever" in desc_low


def cve_lever_condition_key(pkg: str, version_or_branch: str) -> str:
    clean_pkg = str(pkg or "").strip().lower()
    branch = cve_version_minor_branch(version_or_branch)
    if not clean_pkg or not branch:
        return ""
    return f"cve_lever:{clean_pkg}:{branch}"


def _extract_cve_lever_condition_keys(title: str, description: str) -> set[str]:
    text = f"{title or ''}\n{description or ''}"
    keys: set[str] = set()
    for m in _CVE_LEVER_FP_RE.finditer(text):
        ck = cve_lever_condition_key(m.group(1), m.group(2))
        if ck:
            keys.add(ck)
    for m in _CVE_LEVER_TITLE_RE.finditer(text):
        ck = cve_lever_condition_key(m.group(1), m.group(2))
        if ck:
            keys.add(ck)
    return keys


def _extract_lever_cves(lever: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for key in ("cves", "cve_ids"):
        raw = lever.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, Mapping):
                cid = str(item.get("id") or item.get("cve") or "").strip()
            else:
                cid = str(item or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                out.append(cid)
    return out


def _extract_lever_images(lever: Mapping[str, Any]) -> list[str]:
    raw = lever.get("images")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        norm = _normalize_cve_image_ref(item)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def collapse_cve_levers(levers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    exact_buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for lever in levers:
        if not isinstance(lever, Mapping):
            continue
        pkg = str(lever.get("package") or lever.get("pkg") or "").strip()
        fix_ver = str(lever.get("fix_version") or lever.get("fixed_version") or "").strip()
        if not pkg or not fix_ver:
            continue
        crit = int(lever.get("critical") or 0)
        high = int(lever.get("high") or 0)
        if crit + high <= 0:
            continue
        pkg_key = pkg.lower()
        exact_key = (pkg_key, fix_ver)
        imgs = _extract_lever_images(lever)
        cves = _extract_lever_cves(lever)
        bucket = exact_buckets.get(exact_key)
        if bucket is None:
            exact_buckets[exact_key] = {
                "package": pkg,
                "pkg_key": pkg_key,
                "fix_version": fix_ver,
                "critical": crit,
                "high": high,
                "images": list(imgs),
                "image_set": set(imgs),
                "cves": set(cves),
            }
        else:
            bucket["critical"] = max(bucket["critical"], crit)
            bucket["high"] = max(bucket["high"], high)
            for img in imgs:
                if img not in bucket["image_set"]:
                    bucket["image_set"].add(img)
                    bucket["images"].append(img)
            bucket["cves"].update(cves)

    branch_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for bucket in exact_buckets.values():
        branch = cve_version_minor_branch(bucket["fix_version"])
        group_key = (bucket["pkg_key"], branch)
        branch_groups.setdefault(group_key, []).append(bucket)

    collapsed: list[dict[str, Any]] = []
    for (pkg_key, branch), group in branch_groups.items():
        ordered = sorted(group, key=lambda b: cve_version_sort_key(b["fix_version"]))
        winner = ordered[-1]
        superseded = [b["fix_version"] for b in ordered[:-1]]
        total_crit = sum(b["critical"] for b in ordered)
        total_high = sum(b["high"] for b in ordered)
        merged_images: list[str] = []
        seen_imgs: set[str] = set()
        merged_cves: set[str] = set()
        for b in ordered:
            for img in b["images"]:
                if img not in seen_imgs:
                    seen_imgs.add(img)
                    merged_images.append(img)
            merged_cves.update(b["cves"])
        collapsed.append(
            {
                "package": winner["package"],
                "fix_version": winner["fix_version"],
                "minor_branch": branch,
                "superseded_fix_versions": superseded,
                "critical": total_crit,
                "high": total_high,
                "images": merged_images,
                "cves": sorted(merged_cves),
            }
        )

    collapsed.sort(
        key=lambda item: (
            -item["critical"],
            -item["high"],
            -len(item["images"]),
            item["package"].lower(),
            item["minor_branch"],
        )
    )
    return collapsed


def _signal_cve_images(signal: WatchSignal) -> list[str]:
    payload = signal.payload if isinstance(signal.payload, Mapping) else {}
    lever = payload.get("lever") if isinstance(payload.get("lever"), Mapping) else {}
    return _extract_lever_images(lever)


def _signal_condition_key(signal: WatchSignal) -> str:
    payload = signal.payload if isinstance(signal.payload, Mapping) else {}
    if signal.source_type == "cve_lever":
        kind = str(payload.get("kind") or "")
        if kind == "aggregate_lever" or signal.fingerprint.startswith("kube-cve-lever:"):
            lever = payload.get("lever") if isinstance(payload.get("lever"), Mapping) else {}
            pkg = str(lever.get("package") or lever.get("pkg") or "").strip()
            ver = str(
                lever.get("minor_branch")
                or lever.get("fix_version")
                or lever.get("fixed_version")
                or ""
            ).strip()
            if (not pkg or not ver) and signal.fingerprint.startswith("kube-cve-lever:"):
                parts = signal.fingerprint.split(":", 2)
                if len(parts) == 3:
                    pkg = pkg or parts[1]
                    ver = ver or parts[2]
            return cve_lever_condition_key(pkg, ver)
    return canonical_alert_condition_key(
        cluster=signal.cluster or str(payload.get("cluster") or ""),
        alertname=str(payload.get("alertname") or ""),
        namespace=str(payload.get("namespace") or ""),
        target=str(payload.get("target") or ""),
        source_type=signal.source_type,
        title=signal.title,
        summary=signal.summary,
        labels=payload.get("labels") if isinstance(payload.get("labels"), Mapping) else None,
    )


def _signal_canonical_rank(signal: WatchSignal) -> tuple[int, int, int, str]:
    payload = signal.payload if isinstance(signal.payload, Mapping) else {}
    aname = str(payload.get("alertname") or "")
    sev_rank = {"critical": 0, "warning": 1, "info": 2}.get((signal.severity or "").lower(), 3)
    prefer_rule = 0 if aname in ("PersistentVolumeFillingUp", "KubePersistentVolumeFillingUp", "AppNewReleaseLineAvailable", "AppImageOutdated") else 1
    return (sev_rank, int(signal.priority), prefer_rule, signal.fingerprint)


def _kubectl_error_line(proc: subprocess.CompletedProcess[str], *, limit: int = 180) -> str:
    msg = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit {proc.returncode}"
    return msg.splitlines()[-1][:limit]


def resolve_alertmanager_kubectl_auth(
    cfg: KubeWatchConfig,
    cluster: str,
    *,
    now: float | None = None,
) -> tuple[list[str], Path | None, str | None]:
    """Resolve kubectl auth args (`--kubeconfig`/`--context`) for Alertmanager queries, failing closed."""
    override = cfg.alertmanager_clusters.get(cluster)
    if override is None:
        if not cluster or not _SAFE_KUBE_IDENT_RE.match(cluster):
            return ([], None, f"alertmanager:{cluster}:invalid_cluster_context")
        return (["--context", cluster], None, None)

    if override.error:
        return ([], None, f"alertmanager:{cluster}:invalid_auth_config:{override.error}")

    effective_context = override.context or cluster
    if not effective_context or not _SAFE_KUBE_IDENT_RE.match(effective_context):
        return ([], None, f"alertmanager:{cluster}:invalid_auth_config:invalid_context_name")

    if override.kubeconfig:
        raw_kc = override.kubeconfig
        if not raw_kc.strip() or "\x00" in raw_kc or "\n" in raw_kc or "\r" in raw_kc:
            return ([], None, f"alertmanager:{cluster}:invalid_auth_config:invalid_kubeconfig_path")
        kc_path = Path(raw_kc).expanduser()
        try:
            exists = kc_path.exists()
            is_file = kc_path.is_file() if exists else False
            size = kc_path.stat().st_size if is_file else 0
        except (OSError, ValueError):
            return ([], None, f"alertmanager:{cluster}:kubeconfig_unreadable:{kc_path}")
        if not exists:
            return ([], None, f"alertmanager:{cluster}:kubeconfig_missing:{kc_path}")
        if not is_file:
            return ([], None, f"alertmanager:{cluster}:kubeconfig_not_file:{kc_path}")
        if size == 0:
            return ([], None, f"alertmanager:{cluster}:kubeconfig_empty:{kc_path}")

        info = inspect_kubeconfig_token_expiry(kc_path, context=effective_context, now=now)
        if info.get("error"):
            return ([], None, f"alertmanager:{cluster}:{info['error']}:{kc_path}")
        if info.get("expired") is True:
            return ([], None, f"alertmanager:{cluster}:kubeconfig_token_expired:{kc_path}")
        return (["--kubeconfig", str(kc_path), "--context", effective_context], kc_path, None)

    return (["--context", effective_context], None, None)


def inspect_alertmanager_auth_status(
    cfg: KubeWatchConfig,
    *,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return redacted per-cluster Alertmanager auth readiness and token expiry status."""
    seen: list[str] = list(cfg.clusters)
    for extra in cfg.alertmanager_clusters:
        if extra not in seen:
            seen.append(extra)

    out: dict[str, dict[str, Any]] = {}
    for cluster in seen:
        override = cfg.alertmanager_clusters.get(cluster)
        _args, kc_path, err = resolve_alertmanager_kubectl_auth(cfg, cluster, now=now)
        token_status: dict[str, Any] | None = None
        eff_ctx = (override.context or cluster) if override is not None else cluster
        if override is not None and override.kubeconfig and not override.error:
            token_status = inspect_kubeconfig_token_expiry(
                override.kubeconfig,
                context=eff_ctx,
                now=now,
            )
        out[cluster] = {
            "configured": override is not None,
            "context": eff_ctx,
            "kubeconfig": str(kc_path) if kc_path is not None else (override.kubeconfig if override is not None else ""),
            "ok": err is None,
            "error": err,
            "token_status": token_status,
        }
    return out


def fetch_alertmanager_alerts(
    cfg: KubeWatchConfig,
    cluster: str,
    *,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Query Alertmanager v2 active alerts on a single cluster via read-only `kubectl get --raw`."""
    now_val = float(now_fn()) if now_fn is not None else None
    try:
        auth_args, kc_path, auth_err = resolve_alertmanager_kubectl_auth(cfg, cluster, now=now_val)
    except Exception as exc:
        return (None, f"alertmanager:{cluster}:{exc}")
    if auth_err is not None:
        return (None, auth_err)

    if kubectl_runner is not None:
        run = kubectl_runner
    elif kc_path is not None:
        isolated_env = {**os.environ, "KUBECONFIG": str(kc_path)}
        run = lambda args: _default_cmd_runner(["kubectl", *args], timeout=15.0, env=isolated_env)
    else:
        default_env = build_kubectl_env()
        run = lambda args: _default_cmd_runner(["kubectl", *args], timeout=15.0, env=default_env)

    raw_path = (
        f"/api/v1/namespaces/{cfg.alertmanager_namespace}/services/"
        f"{cfg.alertmanager_service}/proxy/api/v2/alerts"
        "?active=true&silenced=false&inhibited=false"
    )
    args = [*auth_args, f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}", "get", "--raw", raw_path]
    try:
        proc = run(args)
    except Exception as exc:
        return (None, f"alertmanager:{cluster}:{exc}")
    if proc.returncode != 0:
        return (None, f"alertmanager:{cluster}:{_kubectl_error_line(proc, limit=180)}")
    try:
        alerts = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        return (None, f"alertmanager:{cluster}:invalid JSON ({exc})")
    if not isinstance(alerts, list):
        return (None, f"alertmanager:{cluster}:unexpected payload type")
    return ([dict(a) for a in alerts if isinstance(a, Mapping)], None)


def collect_alertmanager_signals(
    cfg: KubeWatchConfig,
    *,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> tuple[list[WatchSignal], list[str], list[str]]:
    """Query Alertmanager v2 API on configured clusters via read-only `kubectl get --raw`.

    Returns `(signals, ok_clusters, errors)`.
    """
    kube_root = str(Path(cfg.kube_repo).expanduser().resolve())
    kube_name = Path(kube_root).name
    kube_base_sha = _repo_head_short(kube_root)
    ignored = set(cfg.ignored_alerts)
    critical_human = set(cfg.critical_human_alerts)

    signals: list[WatchSignal] = []
    ok_clusters: list[str] = []
    errors: list[str] = []
    seen_fps: set[str] = set()
    condition_idx: dict[str, int] = {}

    for cluster in cfg.clusters:
        alerts, err = fetch_alertmanager_alerts(cfg, cluster, kubectl_runner=kubectl_runner, now_fn=now_fn)
        if err is not None or alerts is None:
            errors.append(err or f"alertmanager:{cluster}:unknown_error")
            continue

        ok_clusters.append(cluster)
        for alert in alerts:
            labels = alert.get("labels") if isinstance(alert.get("labels"), Mapping) else {}
            annotations = alert.get("annotations") if isinstance(alert.get("annotations"), Mapping) else {}
            alertname = str(labels.get("alertname") or "").strip()
            if not alertname or alertname in ignored:
                continue
            severity = str(labels.get("severity") or "warning").strip().lower()
            namespace = str(labels.get("namespace") or "cluster").strip()
            target = _alert_target_label(labels)
            fp = f"kube-alert:{cluster}:{alertname}:{namespace}:{target}"
            if fp in seen_fps:
                continue
            seen_fps.add(fp)

            summary = str(annotations.get("summary") or annotations.get("description") or alertname).strip()
            description = str(annotations.get("description") or "").strip()

            if _VERSION_ALERT_RE.match(alertname):
                source_type = "version_freshness"
                priority = 2 if severity == "warning" else 3
                det_action = "propose"
                force_human = False
                policy_allow = alertname.endswith("Outdated") and not alertname.startswith("HelmChart")
                title = f"[kube/{cluster}] {summary}" if len(summary) <= 95 else f"[kube/{cluster}] {alertname}: {target}"
            elif _CVE_ALERT_RE.match(alertname):
                source_type = "cve_lever"
                is_crit = severity == "critical" or alertname in critical_human
                priority = 1 if is_crit else 2
                det_action = "escalate_human" if is_crit else "propose"
                force_human = is_crit
                policy_allow = False
                title = f"[kube/{cluster}] {alertname} ({target})"
            else:
                source_type = "alertmanager"
                is_crit = severity == "critical" or alertname in critical_human
                priority = 1 if is_crit else 2
                det_action = "escalate_human" if is_crit else "propose"
                force_human = is_crit
                policy_allow = False
                title = f"[kube/{cluster}] {alertname} ({namespace}/{target})"

            sig = WatchSignal(
                fingerprint=fp,
                source_type=source_type,
                cluster=cluster,
                repo_name=kube_name,
                repo_root=kube_root,
                title=title[:140],
                summary=summary,
                severity=severity,
                priority=priority,
                policy_allowlisted=policy_allow,
                force_human=force_human,
                deterministic_action=det_action,
                reason=f"alertmanager:{severity}",
                labels=("kube-watch", source_type.replace("_", "-"), f"cluster:{cluster}"),
                base_sha=kube_base_sha if source_type == "version_freshness" else "",
                payload={
                    "cluster": cluster,
                    "alertname": alertname,
                    "namespace": namespace,
                    "target": target,
                    "severity": severity,
                    "summary": summary,
                    "description": description[:1500],
                    "labels": dict(labels),
                    "startsAt": str(alert.get("startsAt") or ""),
                },
            )
            ckey = _signal_condition_key(sig)
            if ckey and ckey in condition_idx:
                prev_idx = condition_idx[ckey]
                if _signal_canonical_rank(sig) < _signal_canonical_rank(signals[prev_idx]):
                    signals[prev_idx] = sig
                continue
            if ckey:
                condition_idx[ckey] = len(signals)
            signals.append(sig)
    return signals, ok_clusters, errors


def collect_cve_triage_signals(
    cfg: KubeWatchConfig,
    *,
    cmd_runner: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[WatchSignal], bool, list[str]]:
    """Run `scripts/cve-triage.py` in JSON mode and emit lever-grouped security/hygiene signals."""
    kube_root_path = Path(cfg.kube_repo).expanduser().resolve()
    script = kube_root_path / "scripts" / "cve-triage.py"
    if not script.is_file():
        return [], False, [f"cve-triage:missing {script}"]

    run = cmd_runner or (lambda argv, cwd: _default_cmd_runner(argv, cwd=cwd, timeout=90.0))
    signals: list[WatchSignal] = []
    errors: list[str] = []
    any_ok = False
    kube_root = str(kube_root_path)
    kube_name = kube_root_path.name

    def _run_json(subcmd: str) -> Any | None:
        nonlocal any_ok
        try:
            proc = run(["python3", str(script), subcmd, "--json"], kube_root_path)
        except Exception as exc:
            errors.append(f"cve-triage:{subcmd}:{exc}")
            return None
        if proc.returncode not in (0, 1):
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[-1][:180]
            errors.append(f"cve-triage:{subcmd}:{err}")
            return None
        try:
            parsed = json.loads(proc.stdout or "{}")
        except ValueError as exc:
            errors.append(f"cve-triage:{subcmd}:invalid JSON ({exc})")
            return None
        any_ok = True
        return parsed

    agg = _run_json("aggregate")
    if isinstance(agg, Mapping):
        levers = agg.get("levers") or agg.get("packages") or agg.get("items") or []
    elif isinstance(agg, list):
        levers = agg
    else:
        levers = []

    collapsed_levers = collapse_cve_levers(levers)
    for lever in collapsed_levers[:15]:
        pkg = lever["package"]
        fix_ver = lever["fix_version"]
        minor_branch = lever["minor_branch"]
        superseded = lever["superseded_fix_versions"]
        crit = lever["critical"]
        high = lever["high"]
        images = lever["images"]
        fp = f"kube-cve-lever:{pkg}:{minor_branch}"
        sev = "critical" if crit > 0 else "warning"
        prio = 1 if crit > 0 else 2
        summary = f"Fixable vulnerability lever: {pkg} -> {fix_ver} (Critical={crit}, High={high}, images={len(images)})."
        if superseded:
            summary += f" Superseded lower fixes in branch {minor_branch}: {', '.join(superseded)}."
        signals.append(
            WatchSignal(
                fingerprint=fp,
                source_type="cve_lever",
                cluster="bay",
                repo_name=kube_name,
                repo_root=kube_root,
                title=f"[cve-lever] Bump {pkg} -> {fix_ver} ({crit}C/{high}H across {len(images) or '?'} imgs)"[:140],
                summary=summary,
                severity=sev,
                priority=prio,
                policy_allowlisted=False,
                force_human=False,
                deterministic_action="propose",
                reason="cve_triage_aggregate",
                labels=("kube-watch", "cve-lever", "security"),
                payload={"kind": "aggregate_lever", "lever": dict(lever)},
            )
        )

    waivers = _run_json("waivers")
    if isinstance(waivers, Mapping):
        stale = waivers.get("stale") or waivers.get("now_fixable") or []
        for entry in stale[:10]:
            cve_id = str(entry.get("cve") or entry.get("id") or "") if isinstance(entry, Mapping) else str(entry)
            cve_id = cve_id.strip()
            if not cve_id:
                continue
            fp = f"kube-cve-stale-waiver:{cve_id}"
            signals.append(
                WatchSignal(
                    fingerprint=fp,
                    source_type="cve_lever",
                    cluster="bay",
                    repo_name=kube_name,
                    repo_root=kube_root,
                    title=f"[cve-waiver] Stale waiver {cve_id} now has an upstream fix",
                    summary=f"Waived CVE {cve_id} now reports a fix_version in Harbor and should be rebuilt/unwaived.",
                    severity="warning",
                    priority=2,
                    policy_allowlisted=False,
                    force_human=False,
                    deterministic_action="propose",
                    reason="stale_waiver_fix_available",
                    labels=("kube-watch", "cve-waiver", "security"),
                    payload={"kind": "stale_waiver", "entry": entry if isinstance(entry, Mapping) else {"cve": cve_id}},
                )
            )

    pins = _run_json("pins")
    if isinstance(pins, Mapping):
        at_risk = pins.get("at_risk") or pins.get("missing") or []
        for entry in at_risk[:10]:
            if not isinstance(entry, Mapping):
                continue
            ref = str(entry.get("ref") or entry.get("image") or "").strip()
            if not ref:
                continue
            fp = f"kube-cve-pin-risk:{ref}"
            signals.append(
                WatchSignal(
                    fingerprint=fp,
                    source_type="cve_lever",
                    cluster="bay",
                    repo_name=kube_name,
                    repo_root=kube_root,
                    title=f"[harbor-pin] Deployed tag at retention/missing risk: {ref}"[:140],
                    summary=f"Deployed image tag {ref} is missing from Harbor or near retention eviction.",
                    severity="critical",
                    priority=1,
                    policy_allowlisted=False,
                    force_human=True,
                    deterministic_action="escalate_human",
                    reason="harbor_pin_retention_risk",
                    labels=("kube-watch", "harbor-pin", "security"),
                    payload={"kind": "pin_risk", "entry": dict(entry)},
                )
            )

    return signals, any_ok, errors


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def classify_semver_delta(title: str, body: str = "") -> str:
    """Deterministically classify a Renovate PR into digest/patch/minor/major/unknown."""
    raw_text = f"{title}\n{body[:3000]}"
    if _DIGEST_RE.search(title) or "update digest" in title.lower():
        return "digest"
    text = _MD_LINK_RE.sub(r"\1", raw_text).replace("`", "")
    m = _TO_VERSION_RE.search(text)
    if not m:
        return "unknown"
    v_from = _SEMVER_RE.search(m.group(1))
    v_to = _SEMVER_RE.search(m.group(2))
    if not v_from or not v_to:
        return "unknown"
    f_maj, f_min, f_pat = int(v_from.group(1)), int(v_from.group(2)), int(v_from.group(3) or 0)
    t_maj, t_min, t_pat = int(v_to.group(1)), int(v_to.group(2)), int(v_to.group(3) or 0)
    if t_maj != f_maj:
        return "major"
    if t_min != f_min:
        return "minor"
    if t_pat != f_pat:
        return "patch"
    return "digest"


def _match_any_glob(path: str, globs: Sequence[str]) -> bool:
    norm = path.strip().lstrip("./")
    for pattern in globs:
        if fnmatch.fnmatch(norm, pattern):
            return True
    return False


def evaluate_raw_statuses_strict(
    raw_statuses: Sequence[Mapping[str, Any]],
    required_contexts: Sequence[str],
) -> dict[str, Any]:
    """Apply strict-merge2 semantics: latest status ID per context wins; only literal `success` passes."""
    latest_by_ctx: dict[str, tuple[int, str]] = {}
    for entry in raw_statuses:
        ctx = str(entry.get("context") or "").strip()
        if not ctx:
            continue
        try:
            sid = int(entry.get("id") or 0)
        except (TypeError, ValueError):
            sid = 0
        state = str(entry.get("status") or entry.get("state") or "").strip().lower()
        prev = latest_by_ctx.get(ctx)
        if prev is None or sid >= prev[0]:
            latest_by_ctx[ctx] = (sid, state)

    status_map = {ctx: st for ctx, (_, st) in latest_by_ctx.items()}
    wildcard_contexts = [ctx for ctx in required_contexts if "*" in ctx]
    evaluated: dict[str, str] = {}
    missing_or_pending: list[str] = []
    failed_or_blocked: list[str] = []

    for ctx in required_contexts:
        st = status_map.get(ctx, "missing")
        evaluated[ctx] = st
        if st == "success":
            continue
        if st in ("failure", "error", "warning", "skipped", "cancelled", "unknown"):
            failed_or_blocked.append(ctx)
        else:
            missing_or_pending.append(ctx)

    stability_state = status_map.get("renovate/stability-days", "absent")
    all_required_success = (
        bool(required_contexts)
        and not wildcard_contexts
        and not failed_or_blocked
        and not missing_or_pending
    )
    return {
        "status_map": status_map,
        "required_evaluated": evaluated,
        "wildcard_contexts": wildcard_contexts,
        "failed_or_blocked": failed_or_blocked,
        "missing_or_pending": missing_or_pending,
        "all_required_success": all_required_success,
        "stability_days_status": stability_state,
    }


class RenovatePRCache:
    """Bounded in-memory cache for Renovate PR files and commit statuses."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_RENOVATE_CACHE_MAX_ENTRIES,
        pending_ttl_s: float = DEFAULT_RENOVATE_STATUS_PENDING_TTL_S,
        terminal_ttl_s: float = DEFAULT_RENOVATE_STATUS_TERMINAL_TTL_S,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._pending_ttl_s = max(0.0, float(pending_ttl_s))
        self._terminal_ttl_s = max(0.0, float(terminal_ttl_s))
        self._files: OrderedDict[tuple[str, int, str, str], list[str]] = OrderedDict()
        self._statuses: OrderedDict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = OrderedDict()

    def clear(self) -> None:
        self._files.clear()
        self._statuses.clear()

    def get_files(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
    ) -> list[str] | None:
        if not head_sha:
            return None
        key = (repo, int(pr_number), head_sha, base_sha)
        cached = self._files.get(key)
        if cached is None:
            return None
        self._files.move_to_end(key)
        return list(cached)

    def set_files(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        changed_paths: Sequence[str],
    ) -> None:
        if not head_sha:
            return
        key = (repo, int(pr_number), head_sha, base_sha)
        self._files[key] = list(changed_paths)
        self._files.move_to_end(key)
        while len(self._files) > self._max_entries:
            self._files.popitem(last=False)

    @staticmethod
    def _all_statuses_terminal(
        statuses: Sequence[Mapping[str, Any]],
        *,
        required_contexts: Sequence[str] = (),
    ) -> bool:
        if not statuses:
            return False
        latest_by_ctx: dict[str, tuple[int, str]] = {}
        unnamed_states: list[str] = []
        for entry in statuses:
            if not isinstance(entry, Mapping):
                continue
            ctx = str(entry.get("context") or "").strip()
            try:
                sid = int(entry.get("id") or 0)
            except (TypeError, ValueError):
                sid = 0
            state = str(entry.get("status") or entry.get("state") or "").strip().lower()
            if not ctx:
                unnamed_states.append(state)
                continue
            prev = latest_by_ctx.get(ctx)
            if prev is None or sid >= prev[0]:
                latest_by_ctx[ctx] = (sid, state)
        all_states = [st for _, st in latest_by_ctx.values()] + unnamed_states
        if not all_states:
            return False
        for req_ctx in required_contexts:
            if req_ctx not in latest_by_ctx:
                return False
        return all(st in _TERMINAL_COMMIT_STATUS_STATES for st in all_states)

    def get_statuses(
        self,
        repo: str,
        head_sha: str,
        *,
        now: float,
    ) -> list[dict[str, Any]] | None:
        if not head_sha:
            return None
        key = (repo, head_sha)
        entry = self._statuses.get(key)
        if entry is None:
            return None
        expires_at, cached = entry
        if now >= expires_at:
            self._statuses.pop(key, None)
            return None
        self._statuses.move_to_end(key)
        return [dict(item) for item in cached]

    def set_statuses(
        self,
        repo: str,
        head_sha: str,
        statuses: Sequence[Mapping[str, Any]],
        *,
        now: float,
        required_contexts: Sequence[str] = (),
    ) -> None:
        if not head_sha:
            return
        ttl = (
            self._terminal_ttl_s
            if self._all_statuses_terminal(statuses, required_contexts=required_contexts)
            else self._pending_ttl_s
        )
        key = (repo, head_sha)
        self._statuses[key] = (now + ttl, [dict(item) for item in statuses])
        self._statuses.move_to_end(key)
        while len(self._statuses) > self._max_entries:
            self._statuses.popitem(last=False)


def collect_renovate_pr_signals(
    cfg: KubeWatchConfig,
    *,
    client_factory: Callable[[str], ForgejoClient] | None = None,
    cache: RenovatePRCache | None = None,
    bypass_cache: bool = False,
    now_fn: Callable[[], float] | None = None,
) -> tuple[list[WatchSignal], list[str], list[str]]:
    """Inspect open `renovate/*` PRs across configured Forgejo repos using strict-merge2 checks."""
    if not cfg.renovate_repos:
        return [], [], []

    def _default_factory(api_base: str) -> ForgejoClient:
        token = load_forgejo_token()
        return ForgejoClient(api_base, token, timeout=30.0)

    make_client = client_factory or _default_factory
    clock = now_fn or time.time
    signals: list[WatchSignal] = []
    ok_repos: list[str] = []
    errors: list[str] = []

    for target in cfg.renovate_repos:
        try:
            client = make_client(target.api_base)
            pulls = client.list_pulls(target.repo, state="open", limit=50)
        except Exception as exc:
            errors.append(f"renovate:{target.repo}:{exc}")
            continue

        ok_repos.append(target.repo)
        repo_root = str(Path(target.local_path).expanduser().resolve())
        repo_name = Path(repo_root).name

        branch_cache: dict[str, tuple[str, list[str]]] = {}

        for pr in pulls:
            if not isinstance(pr, Mapping):
                continue
            head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
            base = pr.get("base") if isinstance(pr.get("base"), Mapping) else {}
            head_ref = str(head.get("ref") or "")
            if not head_ref.startswith("renovate/"):
                continue

            pr_number = int(pr.get("number") or 0)
            if pr_number <= 0:
                continue
            title = str(pr.get("title") or f"Renovate PR #{pr_number}").strip()
            body = str(pr.get("body") or "")
            head_sha = str(head.get("sha") or "")
            base_ref = str(base.get("ref") or target.default_branch or "main")
            merge_base = str(pr.get("merge_base") or "")
            is_draft = bool(pr.get("draft")) or bool(_WIP_PREFIX_RE.match(title))
            head_repo = head.get("repo") if isinstance(head.get("repo"), Mapping) else {}
            base_repo = base.get("repo") if isinstance(base.get("repo"), Mapping) else {}
            same_repo = (
                not head_repo
                or not base_repo
                or str(head_repo.get("full_name") or target.repo) == str(base_repo.get("full_name") or target.repo)
            )

            if base_ref not in branch_cache:
                base_sha = ""
                req_contexts: list[str] = []
                try:
                    br = client.get_branch(target.repo, base_ref)
                    if isinstance(br, Mapping):
                        commit = br.get("commit") if isinstance(br.get("commit"), Mapping) else {}
                        base_sha = str(commit.get("id") or "")
                except Exception:
                    base_sha = ""
                try:
                    bp = client.get_branch_protection(target.repo, base_ref)
                    if isinstance(bp, Mapping) and bp.get("enable_status_check"):
                        raw_ctx = bp.get("status_check_contexts")
                        if isinstance(raw_ctx, list):
                            req_contexts = [str(c).strip() for c in raw_ctx if str(c).strip()]
                except Exception:
                    req_contexts = []
                branch_cache[base_ref] = (base_sha, req_contexts)

            live_base_sha, required_contexts = branch_cache[base_ref]
            behind_base = bool(live_base_sha and merge_base and merge_base != live_base_sha)
            pr_base_sha = str(base.get("sha") or merge_base or live_base_sha or "")

            now_ts = float(clock())
            cached_statuses = (
                cache.get_statuses(target.repo, head_sha, now=now_ts)
                if (cache is not None and not bypass_cache and head_sha)
                else None
            )
            if cached_statuses is not None:
                raw_statuses = cached_statuses
            else:
                try:
                    raw_statuses = client.list_commit_statuses(target.repo, head_sha) if head_sha else []
                except Exception as exc:
                    errors.append(f"renovate:{target.repo}#{pr_number}:statuses:{exc}")
                    raw_statuses = []
                else:
                    if cache is not None and head_sha:
                        cache.set_statuses(
                            target.repo,
                            head_sha,
                            raw_statuses,
                            now=now_ts,
                            required_contexts=required_contexts,
                        )

            strict = evaluate_raw_statuses_strict(raw_statuses, required_contexts)

            cached_files = (
                cache.get_files(target.repo, pr_number, head_sha, pr_base_sha)
                if (cache is not None and not bypass_cache and head_sha)
                else None
            )
            if cached_files is not None:
                changed_paths = cached_files
            else:
                try:
                    files = client.list_pull_files(target.repo, pr_number)
                    changed_paths = [str(f.get("filename") or "").strip() for f in files if f.get("filename")]
                except Exception:
                    changed_paths = []
                else:
                    if cache is not None and head_sha:
                        cache.set_files(target.repo, pr_number, head_sha, pr_base_sha, changed_paths)

            semver_delta = classify_semver_delta(title, body)
            blocked_paths = [p for p in changed_paths if _match_any_glob(p, cfg.renovate_blocked_paths)]
            unsafe_paths = [p for p in changed_paths if not _match_any_glob(p, cfg.renovate_safe_paths)]

            first_party_exempt = "docker.butakov.su/" in title or "docker.butakov.su/" in body[:1000]
            stability_status = strict["stability_days_status"]
            stability_ok = (
                stability_status == "success"
                or semver_delta == "digest"
                or first_party_exempt
                or stability_status == "absent"
            )
            if stability_status in ("pending", "failure", "error"):
                stability_ok = False

            deterministic_eligible = (
                not is_draft
                and same_repo
                and bool(changed_paths)
                and not blocked_paths
                and not unsafe_paths
                and semver_delta in ("patch", "digest")
                and stability_ok
                and not strict["wildcard_contexts"]
                and not strict["failed_or_blocked"]
            )

            reasons: list[str] = []
            if is_draft:
                reasons.append("draft")
            if not same_repo:
                reasons.append("fork_pr")
            if not changed_paths:
                reasons.append("no_files")
            if blocked_paths:
                reasons.append(f"blocked_paths:{','.join(blocked_paths[:3])}")
            if unsafe_paths:
                reasons.append(f"unlisted_paths:{','.join(unsafe_paths[:3])}")
            if semver_delta not in ("patch", "digest"):
                reasons.append(f"semver:{semver_delta}")
            if not stability_ok:
                reasons.append(f"stability:{stability_status}")
            if strict["wildcard_contexts"]:
                reasons.append("wildcard_required_context")
            if strict["failed_or_blocked"]:
                reasons.append(f"failed_checks:{','.join(strict['failed_or_blocked'][:3])}")
            if behind_base:
                reasons.append("behind_base")

            diff_text = ""
            if deterministic_eligible and cfg.use_jev:
                diff_text = client.get_pull_diff(target.repo, pr_number)
                if not diff_text.strip():
                    deterministic_eligible = False
                    reasons.append("empty_diff")

            fp = f"renovate:{target.repo}#{pr_number}"
            det_action = "auto_spawn_renovate" if deterministic_eligible else "propose"
            prio = 2 if deterministic_eligible or strict["failed_or_blocked"] else 3

            signals.append(
                WatchSignal(
                    fingerprint=fp,
                    source_type="renovate_pr",
                    cluster="",
                    repo_name=repo_name,
                    repo_root=repo_root,
                    title=f"[renovate] {target.repo}#{pr_number}: {title}"[:140],
                    summary=(
                        f"Renovate PR #{pr_number} ({head_ref} -> {base_ref}, delta={semver_delta}, "
                        f"checks_green={strict['all_required_success']}, behind_base={behind_base})"
                    ),
                    severity="warning" if strict["failed_or_blocked"] else "info",
                    priority=prio,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    policy_allowlisted=deterministic_eligible,
                    force_human=False,
                    deterministic_action=det_action,
                    reason=";".join(reasons) if reasons else "safe_renovate_candidate",
                    labels=("kube-watch", "renovate"),
                    payload={
                        "repo": target.repo,
                        "pr_number": pr_number,
                        "pr_url": str(pr.get("html_url") or ""),
                        "title": title,
                        "body": body[:3000],
                        "head_ref": head_ref,
                        "head_sha": head_sha,
                        "base_ref": base_ref,
                        "merge_base": merge_base,
                        "live_base_sha": live_base_sha,
                        "behind_base": behind_base,
                        "draft": is_draft,
                        "semver_delta": semver_delta,
                        "changed_paths": changed_paths,
                        "blocked_paths": blocked_paths,
                        "unsafe_paths": unsafe_paths,
                        "stability_ok": stability_ok,
                        "strict_checks": strict,
                        "deterministic_eligible": deterministic_eligible,
                        "diff_text": diff_text[:10000],
                    },
                )
            )
    return signals, ok_repos, errors


def _enrich_with_flash(
    router: FlashRouter,
    signal: WatchSignal,
    triage_action: str,
) -> tuple[str, str, dict[str, Any]]:
    """Optionally enrich Bead description using FlashRouter with automatic provider failover."""
    system_prompt = (
        "You are a concise Kubernetes & GitOps triage assistant for the Agent Factory. "
        "Given a structured signal from Alertmanager, CVE triage, or a Forgejo Renovate PR, "
        "return ONLY valid JSON with keys: "
        "'summary' (2-3 concrete sentences), "
        "'steps' (array of 2-4 concise verification/remediation steps), "
        "and 'risk_note' (1 short sentence). "
        "Never recommend bypassing CI, branch protection, or SOPS/RBAC guardrails."
    )
    compact_payload = {
        "source_type": signal.source_type,
        "cluster": signal.cluster,
        "repo": signal.repo_name,
        "title": signal.title,
        "summary": signal.summary,
        "severity": signal.severity,
        "triage_action": triage_action,
        "reason": signal.reason,
        "details": {
            k: v
            for k, v in signal.payload.items()
            if k not in ("diff_text", "body")
        },
    }
    res = router.chat_json(
        system_prompt=system_prompt,
        user_prompt=json.dumps(compact_payload, ensure_ascii=False, sort_keys=True),
        session_prefix=f"kube-watch-{signal.source_type}",
        temperature=0.0,
        role="kube_watch",
        scope="kube_watch_triage",
    )
    if not res.ok or not isinstance(res.parsed, dict):
        return "", "", {"ok": False, "error": res.error, "attempts": list(res.attempts)}
    summary = str(res.parsed.get("summary") or "").strip()
    steps = res.parsed.get("steps") if isinstance(res.parsed.get("steps"), list) else []
    risk_note = str(res.parsed.get("risk_note") or "").strip()
    lines: list[str] = []
    if summary:
        lines.append(summary)
    if steps:
        lines.append("\nSuggested steps:")
        for step in steps[:4]:
            s = str(step or "").strip()
            if s:
                lines.append(f"- {s}")
    if risk_note:
        lines.append(f"\nRisk note: {risk_note}")
    return "\n".join(lines).strip(), f"{res.provider}/{res.model}", {
        "ok": True,
        "provider": res.provider,
        "model": res.model,
        "fallback_used": res.fallback_used,
        "attempts": list(res.attempts),
    }


def _current_pin_line(signal: WatchSignal) -> str | None:
    """Build a 'Current pin' evidence line for version-freshness alerts."""
    if signal.source_type != "version_freshness":
        return None
    target = str(signal.payload.get("target") or "").strip()
    summary = signal.summary or ""
    m = _TO_VERSION_RE.search(summary)
    current_version = m.group(1) if m else ""
    if not target and not current_version:
        return None
    pin_ref = f"{target}:{current_version}" if (target and current_version) else (target or current_version)
    base_sha8 = (signal.base_sha or "")[:8]
    if base_sha8:
        return f"Current pin: `{pin_ref}` at `{base_sha8}`"
    return f"Current pin: `{pin_ref}`"


def _strip_kube_watch_prefix(title: str) -> str:
    return _KUBE_WATCH_PREFIX_RE.sub("", str(title or "")).strip()


def is_operator_skip_decision(option: str = "", decision: str = "") -> bool:
    combined = f"{option or ''} {decision or ''}".strip()
    if not combined:
        return False
    scrubbed = _NEGATED_SKIP_RE.sub(" ", combined)
    return bool(_OPERATOR_SKIP_RE.search(scrubbed))


def _extract_recurrence_history(meta: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(meta, Mapping):
        return []
    raw = meta.get("recurrence_history")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        try:
            at_val = float(entry.get("at") or 0.0)
        except (TypeError, ValueError):
            continue
        if at_val <= 0.0:
            continue
        outcome = str(entry.get("outcome") or "closed").strip().lower()
        if outcome not in _RECURRENCE_OUTCOME_PRIORITY:
            outcome = "closed"
        raw_skipped_at = entry.get("skipped_at")
        skipped_at_val = 0.0
        if raw_skipped_at is not None:
            try:
                skipped_at_val = float(raw_skipped_at)
            except (TypeError, ValueError):
                skipped_at_val = 0.0
        if outcome == "operator_skipped" and skipped_at_val <= 0.0:
            skipped_at_val = at_val
        item_out: dict[str, Any] = {
            "bead_id": str(entry.get("bead_id") or "").strip(),
            "at": at_val,
            "outcome": outcome,
            "fingerprint": str(entry.get("fingerprint") or "").strip(),
            "detail": str(entry.get("detail") or "").strip(),
        }
        if skipped_at_val > 0.0:
            item_out["skipped_at"] = skipped_at_val
        out.append(item_out)
    return out


def _merge_recurrence_entries(
    *groups: Sequence[Mapping[str, Any]],
    now: float,
    retention_s: float,
) -> list[dict[str, Any]]:
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for group in groups:
        for entry in group:
            if not isinstance(entry, Mapping):
                continue
            try:
                at_val = float(entry.get("at") or 0.0)
            except (TypeError, ValueError):
                continue
            if at_val <= 0.0:
                continue
            if retention_s > 0.0 and (now - at_val) >= retention_s:
                continue
            outcome = str(entry.get("outcome") or "closed").strip().lower()
            if outcome not in _RECURRENCE_OUTCOME_PRIORITY:
                outcome = "closed"
            bead_id = str(entry.get("bead_id") or "").strip()
            fingerprint = str(entry.get("fingerprint") or "").strip()
            detail = str(entry.get("detail") or "").strip()
            raw_skipped_at = entry.get("skipped_at")
            cur_skipped_at = 0.0
            if raw_skipped_at is not None:
                try:
                    cur_skipped_at = float(raw_skipped_at)
                except (TypeError, ValueError):
                    cur_skipped_at = 0.0
            if outcome == "operator_skipped":
                if cur_skipped_at <= 0.0:
                    cur_skipped_at = at_val
            else:
                cur_skipped_at = 0.0
            key: tuple[Any, ...] = ("bead", bead_id) if bead_id else ("anon", detail, round(at_val))
            prev = merged.get(key)
            if prev is None:
                new_entry: dict[str, Any] = {
                    "bead_id": bead_id,
                    "at": at_val,
                    "outcome": outcome,
                    "fingerprint": fingerprint,
                    "detail": detail,
                }
                if cur_skipped_at > 0.0:
                    new_entry["skipped_at"] = cur_skipped_at
                merged[key] = new_entry
                continue
            prev_prio = _RECURRENCE_OUTCOME_PRIORITY.get(prev["outcome"], 0)
            cur_prio = _RECURRENCE_OUTCOME_PRIORITY.get(outcome, 0)
            best_outcome = outcome if cur_prio > prev_prio else prev["outcome"]
            best_at = max(prev["at"], at_val)
            prev_skipped_at = float(prev.get("skipped_at") or 0.0)
            best_skipped_at = max(prev_skipped_at, cur_skipped_at)
            if outcome == "operator_skipped" and detail:
                best_detail = detail
            elif prev["outcome"] == "operator_skipped" and prev["detail"]:
                best_detail = prev["detail"]
            else:
                best_detail = detail or prev["detail"]
            merged_entry: dict[str, Any] = {
                "bead_id": bead_id or prev["bead_id"],
                "at": best_at,
                "outcome": best_outcome,
                "fingerprint": fingerprint or prev["fingerprint"],
                "detail": best_detail,
            }
            if best_skipped_at > 0.0:
                merged_entry["skipped_at"] = best_skipped_at
            merged[key] = merged_entry
    items = list(merged.values())
    items.sort(
        key=lambda e: (
            -float(e["at"]),
            -_RECURRENCE_OUTCOME_PRIORITY.get(str(e["outcome"]), 0),
            str(e["bead_id"]),
        )
    )
    return items[:MAX_RECURRENCE_HISTORY_ENTRIES]


def _preserve_recurrence_meta(
    existing: KubeWatchItem | None,
    new_meta: Mapping[str, Any],
    *,
    extra_entries: Sequence[Mapping[str, Any]] = (),
    now: float,
    retention_s: float,
) -> dict[str, Any]:
    out = dict(new_meta)
    ex_meta = existing.meta if (existing is not None and isinstance(existing.meta, Mapping)) else {}
    for key in ("operator_skipped_at", "operator_skip_decision_id", "operator_skip_bead_id"):
        if key in ex_meta and key not in out:
            out[key] = ex_meta[key]
    merged = _merge_recurrence_entries(
        _extract_recurrence_history(ex_meta),
        _extract_recurrence_history(out),
        extra_entries,
        now=now,
        retention_s=retention_s,
    )
    if merged or "recurrence_history" in out:
        out["recurrence_history"] = merged
    return out


def _is_temporary_auto_admission_triage(rec: Any) -> bool:
    meta = getattr(rec, "meta", None)
    if not isinstance(meta, Mapping) or not meta.get("auto_admission"):
        return False
    cat = str(meta.get("admission_category") or "").strip()
    return cat in _TEMPORARY_AUTO_ADMISSION_CATEGORIES


def record_kube_watch_operator_skip(
    ledger: FactoryLedger,
    *,
    issue_id: str = "",
    title: str = "",
    decision_id: str = "",
    decided_at: float | None = None,
    decision_text: str = "",
    repo_name: str = "",
    cfg: KubeWatchConfig | None = None,
) -> dict[str, Any]:
    eff_cfg = cfg or load_kube_watch_config()
    ts = float(decided_at if decided_at is not None else time.time())
    retention_s = max(eff_cfg.flap_window_s, eff_cfg.flap_cooldown_s)
    clean_issue = str(issue_id or "").strip()
    clean_title = _strip_kube_watch_prefix(title)
    title_low = clean_title.lower()
    title_norm = normalize_issue_title_key(clean_title) if clean_title else ""

    matched: dict[str, KubeWatchItem] = {}
    if clean_issue:
        for item in ledger.get_kube_watch_items_by_bead(clean_issue):
            matched[item.fingerprint] = item
    if not matched and title_low:
        for item in ledger.list_kube_watch_items(status=None, limit=500):
            if item.fingerprint in matched or not item.fingerprint.startswith("kube-alert:"):
                continue
            item_clean = _strip_kube_watch_prefix(item.title)
            if not item_clean:
                continue
            if item_clean.lower() == title_low or (
                title_norm and normalize_issue_title_key(item_clean) == title_norm
            ):
                matched[item.fingerprint] = item

    updated_fps: list[str] = []
    eff_repo = str(repo_name or "").strip()
    for fp, item in matched.items():
        if not eff_repo and item.repo_name:
            eff_repo = item.repo_name
        skip_bead_id = clean_issue or item.bead_id
        skip_entry = {
            "bead_id": skip_bead_id,
            "at": ts,
            "skipped_at": ts,
            "outcome": "operator_skipped",
            "fingerprint": fp,
            "detail": decision_id,
        }
        merged_hist = _merge_recurrence_entries(
            _extract_recurrence_history(item.meta),
            [skip_entry],
            now=ts,
            retention_s=retention_s,
        )
        res = ledger.update_kube_watch_item_meta(
            fp,
            {
                "recurrence_history": merged_hist,
                "operator_skipped_at": ts,
                "operator_skip_decision_id": decision_id,
                "operator_skip_bead_id": skip_bead_id,
            },
        )
        if res is not None:
            updated_fps.append(fp)

    triage_updated = False
    if clean_issue and eff_repo and eff_cfg.flap_cooldown_s > 0.0:
        dkey = canonical_dedupe_key("", repo=eff_repo, issue_id=clean_issue)
        ledger.upsert_proactive_triage(
            dedupe_key=dkey,
            issue_id=clean_issue,
            repo=eff_repo,
            verdict="manual_decision",
            reason=f"operator_skipped:{decision_id}",
            evidence=str(decision_text or "")[:240],
            snooze_until=ts + eff_cfg.flap_cooldown_s,
            now=ts,
        )
        triage_updated = True

    return {"matched_fingerprints": updated_fps, "triage_updated": triage_updated}


def _format_bead_description(
    signal: WatchSignal,
    *,
    triage_action: str,
    jev_meta: Mapping[str, Any] | None,
    flash_text: str,
    flash_model: str,
    flap_info: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Return `(description, acceptance_criteria)` for a watcher-created Bead."""
    lines = [
        f"Source: {signal.source_type}",
        f"Fingerprint: `{signal.fingerprint}`",
        f"Triage: `{triage_action}` ({signal.reason or 'deterministic'})",
    ]
    if signal.cluster:
        lines.append(f"Cluster: `{signal.cluster}`")
    if signal.pr_number is not None:
        pr_url = str(signal.payload.get("pr_url") or "")
        lines.append(f"PR: #{signal.pr_number}" + (f" ({pr_url})" if pr_url else ""))
    if signal.head_sha:
        lines.append(f"Head SHA: `{signal.head_sha}`")
    current_pin = _current_pin_line(signal)
    if current_pin:
        lines.append(current_pin)
    if flap_info:
        rec_count = int(flap_info.get("recurrence_count") or 0)
        window_h = round(float(flap_info.get("window_s") or 0.0) / 3600.0, 1)
        reason = str(flap_info.get("reason") or "flapping_downgrade")
        prior_ids = [str(bid).strip() for bid in (flap_info.get("prior_bead_ids") or []) if str(bid).strip()][:5]
        rec_line = f"Recurrence: {rec_count} prior occurrence(s) in {window_h:g}h (reason={reason}"
        if prior_ids:
            rec_line += ", prior: " + ", ".join(f"`{bid}`" for bid in prior_ids)
        rec_line += ")"
        lines.append(rec_line)
    if signal.summary:
        lines.extend(["", signal.summary])
    if flash_text:
        lines.extend(["", f"### Triage Summary ({flash_model})", flash_text])
    if jev_meta:
        dec = jev_meta.get("decision") or {}
        lines.append(
            f"\nJev gate `{jev_meta.get('gate')}` (active={jev_meta.get('active')}): "
            f"action={dec.get('action')} reason={dec.get('reason')}"
        )

    if signal.source_type == "renovate_pr":
        changed = signal.payload.get("changed_paths") or []
        if changed:
            lines.append("\nChanged paths: " + ", ".join(f"`{p}`" for p in changed[:12]))
        acceptance = (
            "Verify exact-head raw checks (strict-merge2: no skipped/pending/missing required contexts), "
            "rebase onto current default branch if behind, run local repo validation, squash-merge only "
            "when all required checks pass on the exact head SHA, and verify post-merge CI + Flux rollout."
        )
    elif signal.source_type == "cve_lever":
        if signal.payload.get("kind") == "aggregate_lever":
            lever = signal.payload.get("lever") if isinstance(signal.payload.get("lever"), Mapping) else {}
            images = _extract_lever_images(lever)
            if images:
                lines.append("\nAffected images: " + ", ".join(f"`{img}`" for img in images))
            cves = _extract_lever_cves(lever)
            if cves:
                lines.append("CVEs: " + ", ".join(cves))
            superseded = lever.get("superseded_fix_versions") or []
            if isinstance(superseded, list) and superseded:
                lines.append(
                    "Superseded fix versions: "
                    + ", ".join(f"`{ver}`" for ver in superseded if str(ver).strip())
                )
        acceptance = (
            "Follow docs/security/cve-image-fix-reference.md: verify producer revision, rebuild affected "
            "image(s) with unique tags, capture raw unfiltered Trivy before/after evidence, and verify "
            "exact-SHA CI and live rollout before closing."
        )
    elif signal.source_type == "version_freshness":
        acceptance = (
            "Translate running component to actual pinned chart/image/warmup-refs target per CLAUDE.md, "
            "render old vs new manifests, ship via Forgejo PR with all required checks green, and verify "
            "Flux reconciliation on bay (and vas where applicable)."
        )
    else:
        acceptance = (
            "Diagnose root cause (read-only first), resolve via GitOps PR or documented operator procedure, "
            "and confirm the Alertmanager alert clears without regressions."
        )

    return "\n".join(lines).strip(), acceptance


def _best_effort_dolt_sync(repo_root: Path, direction: str) -> None:
    if not (repo_root / ".beads" / "config.yaml").is_file():
        return
    cmd = ["bd", "dolt", direction]
    if direction == "push":
        cmd.append("--no-adopt")
    try:
        with _repo_bd_lock(repo_root, timeout=30.0):
            subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        pass


_SAFE_KUBE_IDENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_ALERTNAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_SAFE_LABEL_SELECTOR_RE = re.compile(r"^[A-Za-z0-9._/,=!()\s-]+$")
_FINGERPRINT_LINE_RE = re.compile(r"(?mi)^\s*Fingerprint:\s*`?([^\s`]+)`?")
_CLUSTER_LINE_RE = re.compile(r"(?mi)^\s*Cluster:\s*`?([A-Za-z0-9._-]+)`?")
_KUBE_TITLE_RE = re.compile(r"^\[kube/([A-Za-z0-9._-]+)\]\s+([A-Za-z0-9_.:-]+)\s*(?:\(([^)]+)\))?")


def parse_alert_fingerprint(fingerprint: str) -> dict[str, str] | None:
    """Parse `kube-alert:<cluster>:<alertname>:<namespace>:<target>` preserving colons in target."""
    fp = str(fingerprint or "").strip()
    if not fp.startswith("kube-alert:"):
        return None
    parts = fp.split(":", 4)
    if len(parts) != 5:
        return None
    _, cluster, alertname, namespace, target = parts
    return {
        "fingerprint": fp,
        "cluster": cluster.strip(),
        "alertname": alertname.strip(),
        "namespace": namespace.strip(),
        "target": target.strip(),
    }


def parse_alert_metadata_from_bead(bead: BeadIssue | BeadDetail) -> dict[str, str]:
    """Extract cluster, alertname, namespace, target, and fingerprint from a kube-watch bead."""
    out: dict[str, str] = {}
    desc = str(getattr(bead, "description", "") or "")
    fp_match = _FINGERPRINT_LINE_RE.search(desc)
    if fp_match:
        parsed_fp = parse_alert_fingerprint(fp_match.group(1))
        if parsed_fp:
            for k, v in parsed_fp.items():
                if v:
                    out[k] = v

    if "cluster" not in out:
        cl_match = _CLUSTER_LINE_RE.search(desc)
        if cl_match:
            out["cluster"] = cl_match.group(1).strip()

    if "cluster" not in out:
        for lbl in getattr(bead, "labels", ()) or ():
            s = str(lbl or "").strip()
            if s.startswith("cluster:") and len(s) > len("cluster:"):
                out["cluster"] = s.split(":", 1)[1].strip()
                break

    title = str(getattr(bead, "title", "") or "").strip()
    t_match = _KUBE_TITLE_RE.match(title)
    if t_match:
        t_cluster, t_alert, t_paren = t_match.group(1), t_match.group(2), t_match.group(3)
        if "cluster" not in out and t_cluster:
            out["cluster"] = t_cluster.strip()
        if "alertname" not in out and t_alert:
            out["alertname"] = t_alert.strip()
        if t_paren:
            if "/" in t_paren:
                t_ns, t_target = t_paren.split("/", 1)
                if "namespace" not in out and t_ns.strip():
                    out["namespace"] = t_ns.strip()
                if "target" not in out and t_target.strip():
                    out["target"] = t_target.strip()
            elif "target" not in out and t_paren.strip():
                out["target"] = t_paren.strip()

    return out


def _safe_match_tokens(target: str, alert_labels: Mapping[str, Any] | None) -> list[str]:
    tokens: list[str] = []
    if target and target.strip().lower() != "cluster":
        tokens.append(target.strip().lower())
    if alert_labels:
        for key in ("pod", "job_name", "cronjob", "app", "deployment", "statefulset", "daemonset"):
            val = str(alert_labels.get(key) or "").strip().lower()
            if val and val not in tokens:
                tokens.append(val)
    return tokens


def _item_matches_tokens(item: Mapping[str, Any], tokens: Sequence[str]) -> bool:
    if not tokens:
        return False
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    name = str(meta.get("name") or "").strip().lower()
    labels = meta.get("labels") if isinstance(meta.get("labels"), Mapping) else {}
    owners = meta.get("ownerReferences") if isinstance(meta.get("ownerReferences"), Sequence) else []
    candidates = [name]
    for lbl_key in ("app", "app.kubernetes.io/name", "job-name", "batch.kubernetes.io/job-name"):
        v = str(labels.get(lbl_key) or "").strip().lower()
        if v:
            candidates.append(v)
    for owner in owners:
        if isinstance(owner, Mapping):
            oname = str(owner.get("name") or "").strip().lower()
            if oname:
                candidates.append(oname)
    for tok in tokens:
        for cand in candidates:
            if cand and (cand == tok or cand.startswith(f"{tok}-") or tok in cand):
                return True
    return False


def _project_pod_status(item: Mapping[str, Any]) -> dict[str, Any]:
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
    status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
    c_statuses = status.get("containerStatuses") if isinstance(status.get("containerStatuses"), Sequence) else []
    restarts = 0
    ready_count = 0
    waiting_reasons: list[str] = []
    terminated_reasons: list[str] = []
    has_last_terminated = False
    for cs in c_statuses:
        if not isinstance(cs, Mapping):
            continue
        restarts += int(cs.get("restartCount") or 0)
        if cs.get("ready"):
            ready_count += 1
        state = cs.get("state") if isinstance(cs.get("state"), Mapping) else {}
        waiting = state.get("waiting") if isinstance(state.get("waiting"), Mapping) else {}
        if waiting.get("reason"):
            waiting_reasons.append(f"{cs.get('name', '?')}:{waiting.get('reason')}")
        terminated = state.get("terminated") if isinstance(state.get("terminated"), Mapping) else {}
        if terminated.get("reason") or terminated.get("exitCode") is not None:
            terminated_reasons.append(f"{cs.get('name', '?')}:{terminated.get('reason') or 'exit'}:{terminated.get('exitCode')}")
        last_state = cs.get("lastState") if isinstance(cs.get("lastState"), Mapping) else {}
        last_term = last_state.get("terminated") if isinstance(last_state.get("terminated"), Mapping) else {}
        if last_term:
            has_last_terminated = True
            if last_term.get("reason") or last_term.get("exitCode") is not None:
                terminated_reasons.append(f"{cs.get('name', '?')}(prev):{last_term.get('reason') or 'exit'}:{last_term.get('exitCode')}")

    owners = meta.get("ownerReferences") if isinstance(meta.get("ownerReferences"), Sequence) else []
    owner_str = ""
    if owners and isinstance(owners[0], Mapping):
        owner_str = f"{owners[0].get('kind', '')}/{owners[0].get('name', '')}".strip("/")

    return {
        "name": str(meta.get("name") or ""),
        "phase": str(status.get("phase") or ""),
        "ready": f"{ready_count}/{len(c_statuses)}",
        "restarts": restarts,
        "node": str(spec.get("nodeName") or ""),
        "owner": owner_str,
        "waiting_reasons": waiting_reasons,
        "terminated_reasons": terminated_reasons,
        "_has_last_terminated": has_last_terminated,
        "_unhealthy": (
            str(status.get("phase") or "") not in ("Running", "Succeeded")
            or (len(c_statuses) > 0 and ready_count < len(c_statuses))
            or restarts > 0
            or bool(waiting_reasons)
        ),
    }


def _project_job_status(item: Mapping[str, Any]) -> dict[str, Any]:
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
    raw_conds = status.get("conditions") if isinstance(status.get("conditions"), Sequence) else []
    conds = [
        {
            "type": str(c.get("type") or ""),
            "status": str(c.get("status") or ""),
            "reason": str(c.get("reason") or ""),
            "message": str(c.get("message") or "")[:240],
        }
        for c in raw_conds
        if isinstance(c, Mapping)
    ]
    return {
        "name": str(meta.get("name") or ""),
        "active": int(status.get("active") or 0),
        "succeeded": int(status.get("succeeded") or 0),
        "failed": int(status.get("failed") or 0),
        "conditions": conds,
    }


def _project_cronjob_status(item: Mapping[str, Any]) -> dict[str, Any]:
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
    status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
    return {
        "name": str(meta.get("name") or ""),
        "schedule": str(spec.get("schedule") or ""),
        "suspend": bool(spec.get("suspend", False)),
        "last_schedule_time": str(status.get("lastScheduleTime") or ""),
        "last_successful_time": str(status.get("lastSuccessfulTime") or ""),
    }


def inspect_kube_workload(
    cluster: str,
    namespace: str,
    *,
    target: str = "",
    label_selector: str = "",
    alert_labels: Mapping[str, Any] | None = None,
    tail_lines: int = 40,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Strictly read-only namespace workload inspection (pods/jobs/cronjobs/warning events/bounded logs)."""
    clean_ns = str(namespace or "").strip()
    if not clean_ns or clean_ns.lower() == "cluster":
        return {
            "skipped": True,
            "reason": "cluster_scoped_alert_no_namespace",
            "read_only": True,
            "secrets_excluded": True,
        }
    clean_cluster = str(cluster or "").strip()
    if not _SAFE_KUBE_IDENT_RE.match(clean_cluster):
        return {"skipped": True, "reason": "invalid_cluster", "read_only": True, "secrets_excluded": True}
    if not _SAFE_KUBE_IDENT_RE.match(clean_ns):
        return {"skipped": True, "reason": "invalid_namespace", "read_only": True, "secrets_excluded": True}
    clean_selector = str(label_selector or "").strip()
    if clean_selector and (not _SAFE_LABEL_SELECTOR_RE.match(clean_selector) or "\n" in clean_selector or "\r" in clean_selector):
        return {"skipped": True, "reason": "invalid_label_selector", "read_only": True, "secrets_excluded": True}

    clamped_tail = max(1, min(200, int(tail_lines)))
    if kubectl_runner is not None:
        run = kubectl_runner
    else:
        default_env = build_kubectl_env()
        run = lambda args: _default_cmd_runner(["kubectl", *args], timeout=15.0, env=default_env)
    tokens = _safe_match_tokens(target, alert_labels)
    errors: list[str] = []

    def _get_kind(kind: str, extra: list[str] | None = None) -> list[dict[str, Any]]:
        args = ["--context", clean_cluster, f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}", "-n", clean_ns, "get", kind]
        if extra:
            args.extend(extra)
        args.extend(["-o", "json"])
        try:
            proc = run(args)
        except Exception as exc:
            errors.append(f"{kind}:{exc}")
            return []
        if proc.returncode != 0:
            errors.append(f"{kind}:{_kubectl_error_line(proc, limit=160)}")
            return []
        try:
            payload = json.loads(proc.stdout or "{}")
        except ValueError as exc:
            errors.append(f"{kind}:invalid JSON ({exc})")
            return []
        items = payload.get("items") if isinstance(payload, Mapping) else None
        return [dict(it) for it in items if isinstance(it, Mapping)] if isinstance(items, Sequence) else []

    sel_args = ["-l", clean_selector] if clean_selector else None
    raw_pods = _get_kind("pods", sel_args)
    raw_jobs = _get_kind("jobs", sel_args)
    raw_cronjobs = _get_kind("cronjobs", sel_args)
    raw_events = _get_kind("events", ["--field-selector", "type!=Normal"])

    if clean_selector:
        matched_pods = raw_pods[:10]
        matched_jobs = raw_jobs[:10]
        matched_cronjobs = raw_cronjobs[:10]
    else:
        matched_pods = [p for p in raw_pods if _item_matches_tokens(p, tokens)][:10]
        if not matched_pods:
            matched_pods = [p for p in raw_pods if _project_pod_status(p)["_unhealthy"]][:10]
        matched_jobs = [j for j in raw_jobs if _item_matches_tokens(j, tokens)][:10]
        if not matched_jobs:
            matched_jobs = [j for j in raw_jobs if int((j.get("status") or {}).get("failed") or 0) > 0 or int((j.get("status") or {}).get("active") or 0) > 0][:10]
        matched_cronjobs = [cj for cj in raw_cronjobs if _item_matches_tokens(cj, tokens)][:10]
        if not matched_cronjobs and not tokens:
            matched_cronjobs = raw_cronjobs[:10]

    pods_out: list[dict[str, Any]] = []
    pod_log_candidates: list[tuple[str, bool]] = []
    for p in matched_pods:
        proj = _project_pod_status(p)
        has_prev = bool(proj.pop("_has_last_terminated", False) or proj.get("restarts", 0) > 0)
        proj.pop("_unhealthy", None)
        pods_out.append(proj)
        if proj["name"]:
            pod_log_candidates.append((proj["name"], has_prev))

    jobs_out = [_project_job_status(j) for j in matched_jobs]
    cronjobs_out = [_project_cronjob_status(cj) for cj in matched_cronjobs]

    events_sorted = sorted(
        raw_events,
        key=lambda ev: str(ev.get("lastTimestamp") or ev.get("eventTime") or ""),
        reverse=True,
    )
    if tokens and not clean_selector:
        tok_events = [
            ev
            for ev in events_sorted
            if any(
                tok in str((ev.get("involvedObject") or {}).get("name") or "").lower()
                for tok in tokens
            )
        ]
        if tok_events:
            events_sorted = tok_events
    events_out = [
        {
            "reason": str(ev.get("reason") or ""),
            "message": str(ev.get("message") or "")[:300],
            "involved_object": f"{(ev.get('involvedObject') or {}).get('kind', '')}/{(ev.get('involvedObject') or {}).get('name', '')}".strip("/"),
            "count": int(ev.get("count") or 1),
            "last_timestamp": str(ev.get("lastTimestamp") or ev.get("eventTime") or ""),
        }
        for ev in events_sorted[:10]
    ]

    logs_out: list[dict[str, Any]] = []
    for pod_name, include_prev in pod_log_candidates[:2]:
        for prev_flag in ([False, True] if include_prev else [False]):
            log_args = [
                "--context",
                clean_cluster,
                f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}",
                "-n",
                clean_ns,
                "logs",
                pod_name,
                f"--tail={clamped_tail}",
                "--limit-bytes=16384",
                "--all-containers=true",
            ]
            if prev_flag:
                log_args.append("--previous")
            try:
                proc = run(log_args)
            except Exception as exc:
                errors.append(f"logs:{pod_name}:{'prev:' if prev_flag else ''}{exc}")
                continue
            if proc.returncode != 0:
                errors.append(f"logs:{pod_name}:{'prev:' if prev_flag else ''}{_kubectl_error_line(proc, limit=160)}")
                continue
            text = (proc.stdout or "")[-4000:]
            logs_out.append(
                {
                    "pod": pod_name,
                    "previous": prev_flag,
                    "tail_lines": clamped_tail,
                    "text": text,
                }
            )

    return {
        "skipped": False,
        "cluster": clean_cluster,
        "namespace": clean_ns,
        "label_selector": clean_selector,
        "pods": pods_out,
        "jobs": jobs_out,
        "cronjobs": cronjobs_out,
        "warning_events": events_out,
        "logs": logs_out,
        "errors": errors,
        "read_only": True,
        "secrets_excluded": True,
    }


def verify_kube_alert(
    *,
    ledger: FactoryLedger | None = None,
    config_path: Path | None = None,
    cfg_override: KubeWatchConfig | None = None,
    issue_id: str | None = None,
    cluster: str | None = None,
    alertname: str | None = None,
    namespace: str | None = None,
    target: str | None = None,
    label_selector: str | None = None,
    repo_root: str | Path | None = None,
    inspect: bool | None = None,
    tail_lines: int = 40,
    auto_close: bool = False,
    dry_run: bool = False,
    no_push: bool = False,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    get_bead_detail_fn: Callable[[str | Path, str], tuple[BeadDetail | None, str | None]] | None = None,
    close_bead_fn: Callable[..., dict[str, Any]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Verify live Alertmanager firing state (and optional read-only workload context) for an alert or bead."""
    cfg = cfg_override or load_kube_watch_config(config_path=config_path)
    now_val = float((now_fn or time.time)())
    checked_at = datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    clean_issue = str(issue_id or "").strip() or None
    eff_cluster = str(cluster or "").strip()
    eff_alertname = str(alertname or "").strip()
    eff_namespace = str(namespace or "").strip()
    eff_target = str(target or "").strip()
    eff_selector = str(label_selector or "").strip()
    eff_repo_root = str(Path(repo_root).expanduser().resolve()) if repo_root else ""
    eff_fingerprint = ""
    matched_items: list[KubeWatchItem] = []

    if clean_issue and ledger is not None:
        if getattr(ledger, "read_only", False):
            try:
                matched_items = ledger.get_kube_watch_items_by_bead(clean_issue)
            except (FileNotFoundError, PermissionError, OSError, sqlite3.Error):
                matched_items = []
        else:
            matched_items = ledger.get_kube_watch_items_by_bead(clean_issue)
        if matched_items:
            preferred = next((it for it in matched_items if it.status == "open"), matched_items[0])
            if not eff_repo_root and preferred.repo_root:
                eff_repo_root = preferred.repo_root
            if not eff_fingerprint and preferred.fingerprint.startswith("kube-alert:"):
                eff_fingerprint = preferred.fingerprint
            parsed = parse_alert_fingerprint(preferred.fingerprint)
            if parsed:
                if not eff_cluster:
                    eff_cluster = parsed["cluster"]
                if not eff_alertname:
                    eff_alertname = parsed["alertname"]
                if not eff_namespace:
                    eff_namespace = parsed["namespace"]
                if not eff_target:
                    eff_target = parsed["target"]
            elif not eff_cluster and preferred.cluster:
                eff_cluster = preferred.cluster

    if not eff_repo_root:
        eff_repo_root = str(Path(cfg.kube_repo).expanduser().resolve())

    bead_detail: BeadDetail | None = None
    bead_err: str | None = None
    if clean_issue and (not eff_cluster or not eff_alertname or not eff_fingerprint):
        detail_fn = get_bead_detail_fn or get_bead_detail
        bead_detail, bead_err = detail_fn(eff_repo_root, clean_issue)
        if bead_detail is not None:
            parsed_bead = parse_alert_metadata_from_bead(bead_detail)
            if not eff_fingerprint and parsed_bead.get("fingerprint"):
                eff_fingerprint = parsed_bead["fingerprint"]
            if not eff_cluster and parsed_bead.get("cluster"):
                eff_cluster = parsed_bead["cluster"]
            if not eff_alertname and parsed_bead.get("alertname"):
                eff_alertname = parsed_bead["alertname"]
            if not eff_namespace and parsed_bead.get("namespace"):
                eff_namespace = parsed_bead["namespace"]
            if not eff_target and parsed_bead.get("target"):
                eff_target = parsed_bead["target"]

    if eff_fingerprint:
        parsed_eff = parse_alert_fingerprint(eff_fingerprint)
        if parsed_eff and (
            (cluster and cluster.strip() != parsed_eff["cluster"])
            or (alertname and alertname.strip() != parsed_eff["alertname"])
            or (namespace and namespace.strip() != parsed_eff["namespace"])
            or (target and target.strip() != parsed_eff["target"])
        ):
            eff_fingerprint = ""

    def _fail(err_msg: str) -> dict[str, Any]:
        return {
            "status": "error",
            "verified": False,
            "firing": None,
            "auto_closed": False,
            "auto_close_reason": "",
            "recommended_verdict": "error",
            "issue_id": clean_issue,
            "cluster": eff_cluster,
            "alertname": eff_alertname,
            "namespace": eff_namespace,
            "target": eff_target,
            "fingerprint": eff_fingerprint,
            "repo_root": eff_repo_root,
            "checked_at": checked_at,
            "checked_at_epoch": now_val,
            "alertmanager_total_active": None,
            "matching_alerts": [],
            "related_firing_alerts": [],
            "workload_inspection": None,
            "evidence": err_msg,
            "error": err_msg,
            "read_only": True,
            "secrets_excluded": True,
        }

    if not eff_cluster or not _SAFE_KUBE_IDENT_RE.match(eff_cluster):
        extra = f" ({bead_err})" if bead_err else ""
        return _fail(f"missing_or_invalid_cluster:{eff_cluster or 'none'}{extra}")
    if cfg.clusters and eff_cluster not in cfg.clusters:
        return _fail(f"unknown_cluster:{eff_cluster}:allowed={','.join(cfg.clusters)}")
    if not eff_alertname or not _SAFE_ALERTNAME_RE.match(eff_alertname):
        return _fail(f"missing_or_invalid_alertname:{eff_alertname or 'none'}")
    if eff_namespace and not _SAFE_KUBE_IDENT_RE.match(eff_namespace):
        return _fail(f"invalid_namespace:{eff_namespace}")
    if eff_selector and (not _SAFE_LABEL_SELECTOR_RE.match(eff_selector) or "\n" in eff_selector or "\r" in eff_selector):
        return _fail("invalid_label_selector")

    alerts, fetch_err = fetch_alertmanager_alerts(cfg, eff_cluster, kubectl_runner=kubectl_runner, now_fn=now_fn)
    if fetch_err is not None or alerts is None:
        return _fail(fetch_err or f"alertmanager:{eff_cluster}:unknown_error")

    matching_alerts: list[dict[str, Any]] = []
    related_firing_alerts: list[dict[str, Any]] = []
    for raw_alert in alerts:
        labels = raw_alert.get("labels") if isinstance(raw_alert.get("labels"), Mapping) else {}
        annotations = raw_alert.get("annotations") if isinstance(raw_alert.get("annotations"), Mapping) else {}
        a_name = str(labels.get("alertname") or "").strip()
        if not a_name:
            continue
        a_ns = str(labels.get("namespace") or "cluster").strip()
        a_target = _alert_target_label(labels)
        a_fp = f"kube-alert:{eff_cluster}:{a_name}:{a_ns}:{a_target}"
        alert_entry = {
            "fingerprint": a_fp,
            "alertname": a_name,
            "namespace": a_ns,
            "target": a_target,
            "severity": str(labels.get("severity") or "warning").strip().lower(),
            "summary": str(annotations.get("summary") or annotations.get("description") or a_name).strip(),
            "startsAt": str(raw_alert.get("startsAt") or ""),
            "labels": dict(labels),
        }

        if eff_fingerprint:
            if a_fp == eff_fingerprint:
                matching_alerts.append(alert_entry)
            elif a_name == eff_alertname and (not eff_namespace or eff_namespace == "cluster" or a_ns == eff_namespace):
                related_firing_alerts.append(alert_entry)
        else:
            if a_name != eff_alertname:
                continue
            if eff_namespace and a_ns != eff_namespace:
                continue
            if eff_target and a_target != eff_target:
                related_firing_alerts.append(alert_entry)
            else:
                matching_alerts.append(alert_entry)

    firing = len(matching_alerts) > 0
    status = "firing" if firing else "cleared"
    recommended_verdict = "investigate" if (firing or related_firing_alerts) else "stale"
    should_inspect = inspect if inspect is not None else bool(firing or related_firing_alerts)

    workload_inspection: dict[str, Any] | None = None
    if should_inspect:
        inspect_ns = eff_namespace
        inspect_target = eff_target
        inspect_labels: Mapping[str, Any] | None = None
        if matching_alerts:
            inspect_labels = matching_alerts[0].get("labels")
            if not inspect_ns:
                inspect_ns = str(matching_alerts[0].get("namespace") or "")
            if not inspect_target:
                inspect_target = str(matching_alerts[0].get("target") or "")
        elif related_firing_alerts:
            inspect_labels = related_firing_alerts[0].get("labels")
            if not inspect_ns:
                inspect_ns = str(related_firing_alerts[0].get("namespace") or "")
        workload_inspection = inspect_kube_workload(
            eff_cluster,
            inspect_ns,
            target=inspect_target,
            label_selector=eff_selector,
            alert_labels=inspect_labels,
            tail_lines=tail_lines,
            kubectl_runner=kubectl_runner,
        )

    target_desc = eff_fingerprint or f"{eff_alertname}/{eff_namespace or '*'}/{eff_target or '*'}"
    evidence = (
        f"Alertmanager on {eff_cluster} checked at {checked_at}: "
        f"{len(alerts)} active total, {len(matching_alerts)} matching "
        f"({target_desc}), "
        f"{len(related_firing_alerts)} related firing"
    )

    auto_closed = False
    auto_close_reason = ""
    if auto_close:
        if dry_run:
            auto_close_reason = "dry_run"
        elif not clean_issue:
            auto_close_reason = "missing_issue_id"
        elif firing:
            auto_close_reason = "alert_still_firing"
        elif related_firing_alerts:
            auto_close_reason = "related_alert_still_firing"
        else:
            active_lane = False
            if ledger is not None:
                for ln in ledger.list_lanes(active_only=False):
                    if ln.issue_id == clean_issue and ln.status not in TERMINAL_LANE_STATUSES:
                        active_lane = True
                        break
            if active_lane:
                auto_close_reason = "active_lane_running"
            else:
                detail_fn = get_bead_detail_fn or get_bead_detail
                if bead_detail is None:
                    bead_detail, _ = detail_fn(eff_repo_root, clean_issue)
                already_closed = bead_detail is not None and str(bead_detail.status or "").strip().lower() == "closed"
                did_close_bead = False
                if not already_closed:
                    close_fn = close_bead_fn or close_bead
                    close_reason = f"Verified cleared on {eff_cluster} at {checked_at}: {evidence}"
                    try:
                        close_fn(eff_repo_root, clean_issue, reason=close_reason, push_dolt=not no_push)
                        did_close_bead = True
                    except RuntimeError as exc:
                        if "already closed" not in str(exc).lower():
                            raise

                meta_update = {
                    "verified_cleared_at": checked_at,
                    "verified_cleared_epoch": now_val,
                    "verified_cleared_evidence": evidence,
                }
                repo_name = Path(eff_repo_root).name
                if ledger is not None:
                    resolved_fps: set[str] = set()
                    if eff_fingerprint:
                        if ledger.mark_kube_watch_resolved(eff_fingerprint, now=now_val, meta_update=meta_update) is not None:
                            resolved_fps.add(eff_fingerprint)
                    for item in matched_items:
                        if item.fingerprint not in resolved_fps and item.status != "resolved":
                            if ledger.mark_kube_watch_resolved(item.fingerprint, now=now_val, meta_update=meta_update) is not None:
                                resolved_fps.add(item.fingerprint)
                        if item.repo_name:
                            repo_name = item.repo_name
                    if did_close_bead:
                        rec_fps = set(resolved_fps)
                        if eff_fingerprint:
                            rec_fps.add(eff_fingerprint)
                        for rec_fp in rec_fps:
                            cur_item = ledger.get_kube_watch_item(rec_fp)
                            if cur_item is None:
                                continue
                            merged_hist = _merge_recurrence_entries(
                                _extract_recurrence_history(cur_item.meta),
                                [
                                    {
                                        "bead_id": clean_issue,
                                        "at": now_val,
                                        "outcome": "auto_closed",
                                        "fingerprint": rec_fp,
                                        "detail": "verify_auto_close",
                                    }
                                ],
                                now=now_val,
                                retention_s=max(cfg.flap_window_s, cfg.flap_cooldown_s),
                            )
                            ledger.update_kube_watch_item_meta(
                                rec_fp,
                                {
                                    "recurrence_history": merged_hist,
                                    "closed_at_epoch": now_val,
                                    "closed_bead_id": clean_issue,
                                },
                            )
                    ledger.resolve_alerts(
                        issue_id=clean_issue,
                        source="kube_watch",
                        resolved_by="kube_watch_verified_cleared",
                        now=now_val,
                    )
                    ledger.resolve_proactive_proposals(
                        issue_id=clean_issue,
                        status="closed",
                        verdict="stale",
                        reason=evidence,
                        now=now_val,
                    )
                    dkey = canonical_dedupe_key("", repo=repo_name, issue_id=clean_issue)
                    ledger.upsert_proactive_triage(
                        dedupe_key=dkey,
                        issue_id=clean_issue,
                        repo=repo_name,
                        verdict="stale",
                        reason=f"verified_cleared:{eff_cluster}:{eff_alertname}",
                        evidence=evidence,
                        now=now_val,
                    )
                    ledger.record_event(
                        "kube_watch_verified",
                        {
                            "issue_id": clean_issue,
                            "cluster": eff_cluster,
                            "alertname": eff_alertname,
                            "fingerprint": eff_fingerprint,
                            "firing": False,
                            "auto_closed": True,
                            "checked_at": checked_at,
                            "evidence": evidence,
                        },
                    )
                auto_closed = True
                auto_close_reason = "verified_cleared"

    return {
        "status": status,
        "verified": True,
        "firing": firing,
        "auto_closed": auto_closed,
        "auto_close_reason": auto_close_reason,
        "recommended_verdict": recommended_verdict,
        "issue_id": clean_issue,
        "cluster": eff_cluster,
        "alertname": eff_alertname,
        "namespace": eff_namespace,
        "target": eff_target,
        "fingerprint": eff_fingerprint,
        "repo_root": eff_repo_root,
        "checked_at": checked_at,
        "checked_at_epoch": now_val,
        "alertmanager_total_active": len(alerts),
        "matching_alerts": matching_alerts,
        "related_firing_alerts": related_firing_alerts,
        "workload_inspection": workload_inspection,
        "evidence": evidence,
        "error": None,
        "read_only": True,
        "secrets_excluded": True,
    }


class KubeWatcher:
    """Coordinated cluster/CVE/Renovate watcher integrated into Factory HQ."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        config_path: Path | None = None,
        jev_router: FactoryJevRouter | None = None,
        flash_router: FlashRouter | None = None,
        kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        cve_cmd_runner: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
        forgejo_client_factory: Callable[[str], ForgejoClient] | None = None,
        create_bead_fn: Callable[..., BeadIssue] | None = None,
        list_open_beads_fn: Callable[[str | Path], tuple[list[BeadIssue], str | None]] | None = None,
        get_bead_detail_fn: Callable[[str | Path, str], tuple[BeadDetail | None, str | None]] | None = None,
        list_closed_beads_fn: Callable[..., tuple[list[BeadIssue], str | None]] | None = None,
        close_bead_fn: Callable[..., dict[str, Any]] | None = None,
        notify_human_fn: Callable[[str, str], None] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.ledger = ledger
        self.config_path = config_path
        self.jev_router = jev_router
        self.flash_router = flash_router
        self.kubectl_runner = kubectl_runner
        self.cve_cmd_runner = cve_cmd_runner
        self.forgejo_client_factory = forgejo_client_factory
        self._create_bead = create_bead_fn or create_bead
        self._list_open_beads = list_open_beads_fn or list_open_beads
        self._get_bead_detail = get_bead_detail_fn or get_bead_detail
        self._list_closed_beads = list_closed_beads_fn or list_closed_beads
        self._close_bead = close_bead_fn or close_bead
        self._notify_human = notify_human_fn
        self._now = now_fn or time.time
        self._last_alert_poll: float = 0.0
        self._last_renovate_poll: float = 0.0
        self._last_cve_poll: float = 0.0
        self._renovate_cache = RenovatePRCache()

    def _effective_action_for_mode(self, mode: str, raw_action: str, signal: WatchSignal) -> str:
        if raw_action == "escalate_human":
            return "escalate_human"
        if mode == "propose":
            return "propose"
        if mode == "propose_and_renovate":
            if signal.source_type == "renovate_pr" and raw_action == "auto_spawn_renovate":
                return "auto_spawn_renovate"
            return "propose"
        if mode == "auto_safe":
            if raw_action in ("auto_spawn", "auto_spawn_renovate"):
                return raw_action
            return "propose"
        return "propose"

    def _evaluate_signal(
        self,
        cfg: KubeWatchConfig,
        signal: WatchSignal,
        *,
        jev: FactoryJevRouter | None,
    ) -> tuple[str, dict[str, Any] | None]:
        raw_action = signal.deterministic_action
        jev_meta: dict[str, Any] | None = None

        if cfg.use_jev and jev is not None:
            try:
                if signal.source_type == "renovate_pr":
                    res = jev.gate9_renovate_pr_safety(
                        repo=str(signal.payload.get("repo") or signal.repo_name),
                        pr_number=int(signal.pr_number or 0),
                        head_sha=signal.head_sha,
                        pr={
                            "title": signal.payload.get("title") or signal.title,
                            "body": signal.payload.get("body") or "",
                        },
                        changed_paths=list(signal.payload.get("changed_paths") or []),
                        diff_text=str(signal.payload.get("diff_text") or ""),
                        computed={
                            "semver_delta": signal.payload.get("semver_delta"),
                            "stability_ok": signal.payload.get("stability_ok"),
                            "behind_base": signal.payload.get("behind_base"),
                            "all_required_success": (signal.payload.get("strict_checks") or {}).get("all_required_success"),
                            "deterministic_eligible": signal.payload.get("deterministic_eligible"),
                        },
                    )
                    jev_meta = res.to_dict()
                    raw_action = str(res.decision.get("action") or raw_action)
                else:
                    res = jev.gate8_kube_alert_triage(
                        fingerprint=signal.fingerprint,
                        alert={
                            "title": signal.title,
                            "summary": signal.summary,
                            "source_type": signal.source_type,
                            "payload": signal.payload,
                        },
                        computed={
                            "cluster": signal.cluster,
                            "severity": signal.severity,
                            "source_type": signal.source_type,
                            "policy_allowlisted": signal.policy_allowlisted,
                            "force_human": signal.force_human,
                            "deterministic_action": signal.deterministic_action,
                        },
                    )
                    jev_meta = res.to_dict()
                    raw_action = str(res.decision.get("action") or raw_action)
            except Exception as exc:
                jev_meta = {
                    "gate": "renovate_pr_safety" if signal.source_type == "renovate_pr" else "kube_alert_triage",
                    "active": False,
                    "decision": {"action": "propose" if raw_action != "escalate_human" else "escalate_human", "reason": f"jev_error:{type(exc).__name__}"},
                }
                if raw_action in ("auto_spawn", "auto_spawn_renovate"):
                    raw_action = "propose"

        eff_action = self._effective_action_for_mode(cfg.mode, raw_action, signal)
        return eff_action, jev_meta

    def is_poll_due(
        self,
        cfg_override: KubeWatchConfig | None = None,
        *,
        sources: Sequence[str] | None = None,
    ) -> bool:
        cfg = cfg_override or load_kube_watch_config(config_path=self.config_path)
        if not cfg.enabled or cfg.paused:
            return False
        now = float(self._now())
        requested = set(sources) if sources else {"alerts", "renovate", "cves"}
        if "alerts" in requested and cfg.watch_alerts and (now - self._last_alert_poll >= cfg.alert_poll_interval_s):
            return True
        if "renovate" in requested and cfg.watch_renovate and (now - self._last_renovate_poll >= cfg.renovate_poll_interval_s):
            return True
        if "cves" in requested and cfg.watch_cves and (now - self._last_cve_poll >= cfg.cve_poll_interval_s):
            return True
        return False

    def tick(
        self,
        *,
        cfg_override: KubeWatchConfig | None = None,
        force: bool = False,
        dry_run: bool = False,
        sources: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Run one bounded collection, dedupe, triage, and Bead-creation cycle."""
        cfg = cfg_override or load_kube_watch_config(config_path=self.config_path)
        if not cfg.enabled and not force:
            return {"skipped": True, "reason": "disabled", "created": [], "updated": [], "resolved": [], "errors": []}
        if cfg.paused and not force:
            return {"skipped": True, "reason": "paused", "created": [], "updated": [], "resolved": [], "errors": []}

        now = float(self._now())
        requested = set(sources) if sources else {"alerts", "renovate", "cves"}

        all_signals: list[WatchSignal] = []
        errors: list[str] = []
        polled_sources: list[str] = []
        ok_alert_clusters: set[str] = set()
        active_alert_counts_by_cluster: dict[str, int] = {}
        ok_renovate_repos: set[str] = set()
        cve_ok = False

        if "alerts" in requested and cfg.watch_alerts and (force or now - self._last_alert_poll >= cfg.alert_poll_interval_s):
            self._last_alert_poll = now
            polled_sources.append("alerts")
            sigs, ok_c, errs = collect_alertmanager_signals(cfg, kubectl_runner=self.kubectl_runner, now_fn=self._now)
            all_signals.extend(sigs)
            ok_alert_clusters.update(ok_c)
            for c_name in ok_c:
                active_alert_counts_by_cluster[c_name] = sum(1 for s in sigs if s.cluster == c_name)
            errors.extend(errs)

        if "renovate" in requested and cfg.watch_renovate and (force or now - self._last_renovate_poll >= cfg.renovate_poll_interval_s):
            self._last_renovate_poll = now
            polled_sources.append("renovate")
            sigs, ok_r, errs = collect_renovate_pr_signals(
                cfg,
                client_factory=self.forgejo_client_factory,
                cache=self._renovate_cache,
                bypass_cache=force,
                now_fn=self._now,
            )
            all_signals.extend(sigs)
            ok_renovate_repos.update(ok_r)
            errors.extend(errs)

        if "cves" in requested and cfg.watch_cves and (force or now - self._last_cve_poll >= cfg.cve_poll_interval_s):
            self._last_cve_poll = now
            polled_sources.append("cves")
            sigs, ok_flag, errs = collect_cve_triage_signals(cfg, cmd_runner=self.cve_cmd_runner)
            all_signals.extend(sigs)
            cve_ok = ok_flag
            errors.extend(errs)

        if not polled_sources:
            return {"skipped": True, "reason": "cooldown", "created": [], "updated": [], "resolved": [], "errors": []}

        jev = self.jev_router
        if jev is None and cfg.use_jev:
            try:
                jev = FactoryJevRouter()
            except Exception:
                jev = None

        flash = self.flash_router
        if flash is None and cfg.use_flash:
            providers = load_flash_providers_from_config(list(cfg.flash_providers)) if cfg.flash_providers else None
            flash = FlashRouter(providers=providers, ledger=self.ledger)

        active_lanes: list[LaneRecord] = [
            ln for ln in self.ledger.list_lanes(active_only=False) if ln.status not in TERMINAL_LANE_STATUSES
        ]
        active_issue_ids = {ln.issue_id for ln in active_lanes}

        open_beads_by_repo: dict[str, dict[str, BeadIssue]] = {}
        open_titles_by_repo: dict[str, dict[str, str]] = {}
        open_norm_titles_by_repo: dict[str, dict[str, str]] = {}
        open_beads_ok_repos: set[str] = set()
        open_beads_errors_by_repo: dict[str, str] = {}
        bead_detail_cache: dict[tuple[str, str], BeadDetail | None] = {}
        closed_beads_by_repo: dict[str, list[BeadIssue]] = {}
        closed_beads_window_by_repo: dict[str, float] = {}
        closed_fetch_window_s = max(cfg.cve_closed_cooldown_s, cfg.flap_window_s, cfg.flap_cooldown_s)
        recurrence_retention_s = max(0.0, cfg.flap_window_s, cfg.flap_cooldown_s)
        pulled_repos: set[str] = set()
        dirty_dolt_repos: set[str] = set()

        def _get_cached_detail(repo_root: str, bead_id: str) -> BeadDetail | None:
            key = (repo_root, bead_id)
            if key in bead_detail_cache:
                return bead_detail_cache[key]
            try:
                detail, err = self._get_bead_detail(repo_root, bead_id)
            except Exception:
                detail, err = None, "error"
            result = detail if (not err and detail is not None) else None
            bead_detail_cache[key] = result
            return result

        def _ensure_repo_closed_beads(repo_root: str, cooldown_s: float) -> list[BeadIssue]:
            eff_window = max(float(cooldown_s), closed_fetch_window_s)
            if repo_root in closed_beads_by_repo and closed_beads_window_by_repo.get(repo_root, -1.0) >= eff_window:
                return closed_beads_by_repo[repo_root]
            closed_after = datetime.fromtimestamp(
                max(0.0, now - eff_window), tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                try:
                    issues, err = self._list_closed_beads(repo_root, closed_after=closed_after)
                except TypeError:
                    issues, err = self._list_closed_beads(repo_root)
            except Exception as exc:
                issues, err = [], str(exc)
            result = list(issues) if not err else []
            closed_beads_by_repo[repo_root] = result
            closed_beads_window_by_repo[repo_root] = eff_window
            return result

        def _item_condition_key(item: KubeWatchItem) -> str:
            meta_ck = str((item.meta or {}).get("condition_key") or "").strip()
            if meta_ck:
                return meta_ck
            parts = (item.fingerprint or "").split(":")
            if len(parts) >= 5 and parts[0] == "kube-alert":
                return canonical_alert_condition_key(
                    cluster=parts[1],
                    alertname=parts[2],
                    namespace=parts[3],
                    target=":".join(parts[4:]),
                    source_type=item.source_type,
                    title=item.title,
                    summary=str((item.meta or {}).get("last_summary") or ""),
                )
            if (item.fingerprint or "").startswith("kube-cve-lever:"):
                lever_parts = item.fingerprint.split(":", 2)
                if len(lever_parts) == 3:
                    return cve_lever_condition_key(lever_parts[1], lever_parts[2])
            return ""

        open_condition_beads: dict[str, str] = {}
        try:
            for tracked in self.ledger.list_kube_watch_items(status="open"):
                if not tracked.bead_id:
                    continue
                if (tracked.meta or {}).get("canonical_image_covered"):
                    continue
                tck = _item_condition_key(tracked)
                if tck and tck not in open_condition_beads:
                    open_condition_beads[tck] = tracked.bead_id
        except Exception:
            open_condition_beads = {}

        prior_condition_items: dict[str, list[KubeWatchItem]] = {}
        try:
            for tracked in self.ledger.list_kube_watch_items(status=None, limit=1000):
                tck = _item_condition_key(tracked)
                if tck:
                    prior_condition_items.setdefault(tck, []).append(tracked)
        except Exception:
            prior_condition_items = {}

        def _ensure_repo_beads(repo_root: str) -> None:
            if repo_root in open_beads_by_repo:
                return
            if not dry_run and cfg.sync_dolt and repo_root not in pulled_repos:
                pulled_repos.add(repo_root)
                _best_effort_dolt_sync(Path(repo_root), "pull")
            issues, err = self._list_open_beads(repo_root)
            if not err:
                open_beads_ok_repos.add(repo_root)
            else:
                open_beads_errors_by_repo[repo_root] = err
            open_beads_by_repo[repo_root] = {b.id: b for b in issues}
            open_titles_by_repo[repo_root] = {b.title.strip().lower(): b.id for b in issues}
            norm_map: dict[str, str] = {}
            for b in issues:
                nk = normalize_issue_title_key(b.title)
                if nk and nk not in norm_map:
                    norm_map[nk] = b.id
                if _is_canonical_cve_lever_bead(b):
                    for ck in _extract_cve_lever_condition_keys(b.title, b.description):
                        prev_id = open_condition_beads.get(ck, "")
                        if not prev_id or (
                            prev_id not in open_beads_by_repo[repo_root]
                            and prev_id not in active_issue_ids
                        ):
                            open_condition_beads[ck] = b.id
            open_norm_titles_by_repo[repo_root] = norm_map

        triage_by_issue: dict[str, Any] = {}
        try:
            for rec in self.ledger.list_proactive_triage():
                if not rec.issue_id:
                    continue
                prev = triage_by_issue.get(rec.issue_id)
                if prev is None or rec.triaged_at >= prev.triaged_at:
                    triage_by_issue[rec.issue_id] = rec
        except Exception:
            triage_by_issue = {}

        cancelled_lanes_by_issue: dict[str, list[LaneRecord]] = {}
        operator_skip_events: list[Any] = []
        skip_window_s = max(cfg.flap_window_s, cfg.flap_cooldown_s)
        if cfg.flap_window_s > 0.0 and cfg.flap_cooldown_s > 0.0:
            try:
                for ln in self.ledger.list_lanes(active_only=False):
                    if ln.status != "CANCELLED" or not ln.issue_id:
                        continue
                    ln_ts = float(ln.completed_at or ln.updated_at or 0.0)
                    if ln_ts > 0.0 and (now - ln_ts) < cfg.flap_window_s:
                        cancelled_lanes_by_issue.setdefault(ln.issue_id, []).append(ln)
            except Exception:
                cancelled_lanes_by_issue = {}
            try:
                since_ts = max(0.0, now - skip_window_s)
                for ev in self.ledger.list_events(kind="human_decision", since=since_ts):
                    payload = ev.payload if isinstance(ev.payload, Mapping) else {}
                    if is_operator_skip_decision(
                        str(payload.get("option") or ""),
                        str(payload.get("decision") or ""),
                    ):
                        operator_skip_events.append(ev)
            except Exception:
                operator_skip_events = []

        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        escalated: list[dict[str, Any]] = []
        seen_fingerprints: set[str] = set()
        seen_condition_keys: set[str] = set()
        seen_bead_ids: set[str] = set()

        all_signals.sort(key=lambda s: (s.priority, s.fingerprint))

        for signal in all_signals:
            seen_fingerprints.add(signal.fingerprint)
            cond_key = _signal_condition_key(signal)
            if cond_key:
                seen_condition_keys.add(cond_key)
            existing = self.ledger.get_kube_watch_item(signal.fingerprint)
            _ensure_repo_beads(signal.repo_root)
            repo_open_beads = open_beads_by_repo[signal.repo_root]

            already_tracked_open = (
                existing is not None
                and (
                    (existing.bead_id and existing.bead_id in repo_open_beads)
                    or (existing.bead_id and existing.bead_id in active_issue_ids)
                )
            )
            if already_tracked_open and existing is not None and existing.meta.get("canonical_image_covered"):
                cov_ids = [
                    str(cid).strip()
                    for cid in (existing.meta.get("covering_bead_ids") or [])
                    if str(cid).strip()
                ]
                cov_imgs = {
                    str(img).strip()
                    for img in (existing.meta.get("covered_images") or [])
                    if str(img).strip()
                }
                cur_imgs = _signal_cve_images(signal)
                all_cov_open = bool(cov_ids) and all(
                    (cid in repo_open_beads or cid in active_issue_ids) for cid in cov_ids
                )
                all_imgs_cov = bool(cur_imgs) and all(
                    bool(_cve_image_match_variants(img) & cov_imgs) for img in cur_imgs
                )
                if not (all_cov_open and all_imgs_cov):
                    already_tracked_open = False
                else:
                    for cid in cov_ids:
                        seen_bead_ids.add(cid)
            already_handled_same_renovate_sha = bool(
                existing is not None
                and signal.source_type == "renovate_pr"
                and existing.status == "open"
                and existing.bead_id
                and signal.head_sha
                and existing.head_sha == signal.head_sha
            )
            sha_changed = bool(
                existing is not None
                and signal.source_type == "renovate_pr"
                and signal.head_sha
                and existing.head_sha
                and signal.head_sha != existing.head_sha
            )

            if (already_tracked_open or already_handled_same_renovate_sha) and not sha_changed:
                if existing.bead_id:
                    seen_bead_ids.add(existing.bead_id)
                    if cond_key:
                        open_condition_beads.setdefault(cond_key, existing.bead_id)
                if not dry_run:
                    meta_out = {**existing.meta, "last_summary": signal.summary}
                    if cond_key:
                        meta_out["condition_key"] = cond_key
                    meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                    self.ledger.upsert_kube_watch_item(
                        fingerprint=signal.fingerprint,
                        source_type=signal.source_type,
                        cluster=signal.cluster,
                        repo_name=signal.repo_name,
                        repo_root=signal.repo_root,
                        title=signal.title,
                        severity=signal.severity,
                        bead_id=existing.bead_id,
                        pr_number=signal.pr_number,
                        head_sha=signal.head_sha,
                        triage_action=existing.triage_action,
                        status="open",
                        meta=meta_out,
                        now=now,
                    )
                updated.append({"fingerprint": signal.fingerprint, "bead_id": existing.bead_id, "action": "deduped"})
                continue

            if not already_tracked_open:
                triage_cand_ids: list[str] = []
                if existing is not None and existing.bead_id and not (existing.meta or {}).get("canonical_image_covered"):
                    triage_cand_ids.append(existing.bead_id)
                if cond_key:
                    for prior_item in prior_condition_items.get(cond_key, []):
                        if (prior_item.meta or {}).get("canonical_image_covered"):
                            continue
                        if prior_item.bead_id and prior_item.bead_id not in triage_cand_ids:
                            triage_cand_ids.append(prior_item.bead_id)
                triage_suppressed = False
                for cand_id in triage_cand_ids:
                    prev_triage = triage_by_issue.get(cand_id)
                    if prev_triage is None:
                        continue
                    dup_match = _DUPLICATE_OF_RE.search(f"{prev_triage.evidence or ''} {prev_triage.reason or ''}")
                    if dup_match:
                        canon_id = dup_match.group(1).strip()
                        if canon_id and (canon_id in repo_open_beads or canon_id in active_issue_ids):
                            seen_bead_ids.add(canon_id)
                            if cond_key:
                                open_condition_beads[cond_key] = canon_id
                            if not dry_run:
                                meta_out = {
                                    **(existing.meta if existing is not None else {}),
                                    "last_summary": signal.summary,
                                    "linked_duplicate_of": canon_id,
                                }
                                if cond_key:
                                    meta_out["condition_key"] = cond_key
                                meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                                self.ledger.upsert_kube_watch_item(
                                    fingerprint=signal.fingerprint,
                                    source_type=signal.source_type,
                                    cluster=signal.cluster,
                                    repo_name=signal.repo_name,
                                    repo_root=signal.repo_root,
                                    title=signal.title,
                                    severity=signal.severity,
                                    bead_id=canon_id,
                                    pr_number=signal.pr_number,
                                    head_sha=signal.head_sha,
                                    triage_action=(
                                        existing.triage_action if existing is not None else signal.deterministic_action
                                    ),
                                    status="open",
                                    meta=meta_out,
                                    now=now,
                                )
                            updated.append({"fingerprint": signal.fingerprint, "bead_id": canon_id, "action": "triage_duplicate_linked"})
                            triage_suppressed = True
                            break
                    if prev_triage.verdict == "stale":
                        if prev_triage.snooze_until > now:
                            updated.append({"fingerprint": signal.fingerprint, "bead_id": cand_id, "action": "triage_snoozed"})
                            triage_suppressed = True
                            break
                        if (
                            signal.source_type == "cve_lever"
                            and signal.fingerprint.startswith("kube-cve-lever:")
                            and cfg.cve_closed_cooldown_s > 0
                            and (now - prev_triage.triaged_at) < cfg.cve_closed_cooldown_s
                        ):
                            updated.append(
                                {
                                    "fingerprint": signal.fingerprint,
                                    "bead_id": cand_id,
                                    "action": "triage_stale_suppressed",
                                }
                            )
                            triage_suppressed = True
                            break
                if triage_suppressed:
                    continue

            if not already_tracked_open and cond_key:
                cond_bead = open_condition_beads.get(cond_key, "")
                if cond_bead and (cond_bead in repo_open_beads or cond_bead in active_issue_ids):
                    seen_bead_ids.add(cond_bead)
                    if not dry_run:
                        meta_out = {**(existing.meta if existing is not None else {}), "last_summary": signal.summary, "condition_key": cond_key}
                        meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                        self.ledger.upsert_kube_watch_item(
                            fingerprint=signal.fingerprint,
                            source_type=signal.source_type,
                            cluster=signal.cluster,
                            repo_name=signal.repo_name,
                            repo_root=signal.repo_root,
                            title=signal.title,
                            severity=signal.severity,
                            bead_id=cond_bead,
                            pr_number=signal.pr_number,
                            head_sha=signal.head_sha,
                            triage_action=existing.triage_action if existing is not None else signal.deterministic_action,
                            status="open",
                            meta=meta_out,
                            now=now,
                        )
                    updated.append({"fingerprint": signal.fingerprint, "bead_id": cond_bead, "action": "condition_deduped"})
                    continue

            existing_title_bead = open_titles_by_repo[signal.repo_root].get(signal.title.strip().lower(), "")
            if not existing_title_bead:
                nk = normalize_issue_title_key(signal.title)
                if nk:
                    existing_title_bead = open_norm_titles_by_repo[signal.repo_root].get(nk, "")
            if not already_tracked_open and existing_title_bead:
                seen_bead_ids.add(existing_title_bead)
                if cond_key:
                    open_condition_beads.setdefault(cond_key, existing_title_bead)
                if not dry_run:
                    meta_out = {**(existing.meta if existing is not None else {}), "last_summary": signal.summary}
                    if cond_key:
                        meta_out["condition_key"] = cond_key
                    meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                    self.ledger.upsert_kube_watch_item(
                        fingerprint=signal.fingerprint,
                        source_type=signal.source_type,
                        cluster=signal.cluster,
                        repo_name=signal.repo_name,
                        repo_root=signal.repo_root,
                        title=signal.title,
                        severity=signal.severity,
                        bead_id=existing_title_bead,
                        pr_number=signal.pr_number,
                        head_sha=signal.head_sha,
                        triage_action=existing.triage_action if existing is not None else signal.deterministic_action,
                        status="open",
                        meta=meta_out,
                        now=now,
                    )
                updated.append({"fingerprint": signal.fingerprint, "bead_id": existing_title_bead, "action": "title_deduped"})
                continue

            if (
                not already_tracked_open
                and signal.source_type == "cve_lever"
                and (
                    signal.payload.get("kind") == "aggregate_lever"
                    or signal.fingerprint.startswith("kube-cve-lever:")
                )
                and signal.repo_root in open_beads_ok_repos
            ):
                cur_imgs = _signal_cve_images(signal)
                if cur_imgs:
                    img_variant_map = {img: _cve_image_match_variants(img) for img in cur_imgs}
                    bead_hits: list[tuple[int, str, set[str]]] = []
                    for cand_bead in repo_open_beads.values():
                        if not _is_canonical_cve_lever_bead(cand_bead):
                            continue
                        detail: BeadDetail | None = None
                        if not (cand_bead.description or "").strip():
                            detail = _get_cached_detail(signal.repo_root, cand_bead.id)
                        if not _is_canonical_cve_lever_bead(cand_bead, detail):
                            continue
                        desc_text = (detail.description if detail is not None else "") or cand_bead.description
                        notes_text = detail.notes if detail is not None else ""
                        tracked_imgs = _extract_bead_tracked_images(
                            f"{cand_bead.title}\n{desc_text}\n{notes_text}"
                        )
                        if not tracked_imgs:
                            continue
                        matched_imgs = {
                            img for img, variants in img_variant_map.items() if variants & tracked_imgs
                        }
                        if matched_imgs:
                            bead_hits.append((len(matched_imgs), cand_bead.id, matched_imgs))
                    if bead_hits:
                        bead_hits.sort(key=lambda entry: (-entry[0], entry[1]))
                        covered_set: set[str] = set()
                        covering_bead_ids: list[str] = []
                        covered_variants: set[str] = set()
                        for _, bid, matched_imgs in bead_hits:
                            if matched_imgs - covered_set:
                                covering_bead_ids.append(bid)
                                covered_set.update(matched_imgs)
                                for img in matched_imgs:
                                    covered_variants.update(img_variant_map[img])
                                if len(covered_set) == len(cur_imgs):
                                    break
                        if len(covered_set) == len(cur_imgs) and covering_bead_ids:
                            for cid in covering_bead_ids:
                                seen_bead_ids.add(cid)
                            if not dry_run:
                                meta_out = {
                                    **(existing.meta if existing is not None else {}),
                                    "last_summary": signal.summary,
                                    "canonical_image_covered": True,
                                    "covering_bead_ids": covering_bead_ids,
                                    "covered_images": sorted(covered_variants),
                                }
                                if cond_key:
                                    meta_out["condition_key"] = cond_key
                                meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                                self.ledger.upsert_kube_watch_item(
                                    fingerprint=signal.fingerprint,
                                    source_type=signal.source_type,
                                    cluster=signal.cluster,
                                    repo_name=signal.repo_name,
                                    repo_root=signal.repo_root,
                                    title=signal.title,
                                    severity=signal.severity,
                                    bead_id=covering_bead_ids[0],
                                    pr_number=signal.pr_number,
                                    head_sha=signal.head_sha,
                                    triage_action=(
                                        existing.triage_action if existing is not None else signal.deterministic_action
                                    ),
                                    status="open",
                                    meta=meta_out,
                                    now=now,
                                )
                            updated.append(
                                {
                                    "fingerprint": signal.fingerprint,
                                    "bead_id": covering_bead_ids[0],
                                    "covering_bead_ids": covering_bead_ids,
                                    "action": "canonical_image_covered",
                                }
                            )
                            continue

            if (
                not already_tracked_open
                and signal.source_type == "cve_lever"
                and signal.fingerprint.startswith("kube-cve-lever:")
                and cfg.cve_closed_cooldown_s > 0
                and signal.repo_root in open_beads_ok_repos
            ):
                prior_items_for_sig: list[KubeWatchItem] = []
                seen_prior_fps: set[str] = set()
                if existing is not None:
                    prior_items_for_sig.append(existing)
                    seen_prior_fps.add(existing.fingerprint)
                if cond_key:
                    for pitem in prior_condition_items.get(cond_key, []):
                        if pitem.fingerprint not in seen_prior_fps:
                            prior_items_for_sig.append(pitem)
                            seen_prior_fps.add(pitem.fingerprint)

                persisted_closed_hit: tuple[str, float] | None = None
                for pitem in prior_items_for_sig:
                    raw_ep = (pitem.meta or {}).get("closed_at_epoch")
                    if raw_ep is None:
                        continue
                    try:
                        ep_val = float(raw_ep)
                    except (TypeError, ValueError):
                        continue
                    if ep_val > 0 and (now - ep_val) < cfg.cve_closed_cooldown_s:
                        persisted_closed_hit = (
                            str((pitem.meta or {}).get("closed_bead_id") or pitem.bead_id),
                            ep_val,
                        )
                        break

                if persisted_closed_hit is not None:
                    closed_id, closed_ep = persisted_closed_hit
                    updated.append(
                        {
                            "fingerprint": signal.fingerprint,
                            "bead_id": closed_id,
                            "action": "closed_bead_suppressed",
                            "closed_at_epoch": closed_ep,
                        }
                    )
                    continue

                repo_closed_beads = _ensure_repo_closed_beads(signal.repo_root, closed_fetch_window_s)
                closed_by_id = {cb.id: cb for cb in repo_closed_beads if cb.id}
                linked_dup_id = ""
                closed_match: tuple[str, float, str] | None = None

                for pitem in prior_items_for_sig:
                    if (pitem.meta or {}).get("canonical_image_covered"):
                        continue
                    pbid = (pitem.bead_id or "").strip()
                    if not pbid or pbid in repo_open_beads or pbid in active_issue_ids:
                        continue
                    c_issue = closed_by_id.get(pbid)
                    c_detail: BeadDetail | None = None
                    if c_issue is None:
                        c_detail = _get_cached_detail(signal.repo_root, pbid)
                    c_reason = (c_issue.close_reason if c_issue is not None else (c_detail.close_reason if c_detail is not None else "")) or ""
                    c_desc = (c_issue.description if c_issue is not None else (c_detail.description if c_detail is not None else "")) or ""
                    dup_match = _DUPLICATE_OF_RE.search(f"{c_reason} {c_desc}")
                    if dup_match:
                        canon_id = dup_match.group(1).strip()
                        if canon_id and (canon_id in repo_open_beads or canon_id in active_issue_ids):
                            linked_dup_id = canon_id
                            break
                    c_ts_str = (
                        (c_issue.closed_at or c_issue.updated_at)
                        if c_issue is not None
                        else ((c_detail.closed_at or c_detail.updated_at) if c_detail is not None else "")
                    )
                    c_ts = parse_iso_timestamp(c_ts_str)
                    if c_ts is not None:
                        if (now - c_ts) < cfg.cve_closed_cooldown_s:
                            closed_match = (pbid, c_ts, c_reason)
                            break
                    elif (
                        c_issue is None
                        and c_detail is None
                        and pitem.status == "open"
                        and not (pitem.meta or {}).get("canonical_image_covered")
                        and (now - pitem.last_seen_at) < cfg.cve_closed_cooldown_s
                    ):
                        closed_match = (pbid, now, "prior_tracked_bead_closed")
                        break

                if not linked_dup_id and closed_match is None:
                    sig_fp_low = signal.fingerprint.lower()
                    sig_title_low = signal.title.strip().lower()
                    sig_title_norm = normalize_issue_title_key(signal.title)
                    for cb in repo_closed_beads:
                        cb_desc = cb.description or ""
                        cb_title = cb.title or ""
                        matches_sig = (
                            sig_fp_low in cb_desc.lower()
                            or (bool(cond_key) and cond_key in _extract_cve_lever_condition_keys(cb_title, cb_desc))
                            or cb_title.strip().lower() == sig_title_low
                            or (bool(sig_title_norm) and normalize_issue_title_key(cb_title) == sig_title_norm)
                        )
                        if not matches_sig:
                            continue
                        dup_match = _DUPLICATE_OF_RE.search(f"{cb.close_reason or ''} {cb_desc}")
                        if dup_match:
                            canon_id = dup_match.group(1).strip()
                            if canon_id and (canon_id in repo_open_beads or canon_id in active_issue_ids):
                                linked_dup_id = canon_id
                                break
                        cb_ts = parse_iso_timestamp(cb.closed_at or cb.updated_at)
                        if cb_ts is not None and (now - cb_ts) < cfg.cve_closed_cooldown_s:
                            closed_match = (cb.id, cb_ts, cb.close_reason or "")
                            break

                if linked_dup_id:
                    seen_bead_ids.add(linked_dup_id)
                    if cond_key:
                        open_condition_beads[cond_key] = linked_dup_id
                    if not dry_run:
                        meta_out = {
                            **(existing.meta if existing is not None else {}),
                            "last_summary": signal.summary,
                            "linked_duplicate_of": linked_dup_id,
                        }
                        if cond_key:
                            meta_out["condition_key"] = cond_key
                        meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                        self.ledger.upsert_kube_watch_item(
                            fingerprint=signal.fingerprint,
                            source_type=signal.source_type,
                            cluster=signal.cluster,
                            repo_name=signal.repo_name,
                            repo_root=signal.repo_root,
                            title=signal.title,
                            severity=signal.severity,
                            bead_id=linked_dup_id,
                            pr_number=signal.pr_number,
                            head_sha=signal.head_sha,
                            triage_action=(
                                existing.triage_action if existing is not None else signal.deterministic_action
                            ),
                            status="open",
                            meta=meta_out,
                            now=now,
                        )
                    updated.append(
                        {
                            "fingerprint": signal.fingerprint,
                            "bead_id": linked_dup_id,
                            "action": "closed_duplicate_linked",
                        }
                    )
                    continue

                if closed_match is not None:
                    closed_id, closed_ep, _ = closed_match
                    if not dry_run:
                        meta_out = {
                            **(existing.meta if existing is not None else {}),
                            "last_summary": signal.summary,
                            "closed_bead_id": closed_id,
                            "closed_at_epoch": closed_ep,
                            "suppression_reason": "closed_bead_cooldown",
                        }
                        if cond_key:
                            meta_out["condition_key"] = cond_key
                        meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                        self.ledger.upsert_kube_watch_item(
                            fingerprint=signal.fingerprint,
                            source_type=signal.source_type,
                            cluster=signal.cluster,
                            repo_name=signal.repo_name,
                            repo_root=signal.repo_root,
                            title=signal.title,
                            severity=signal.severity,
                            bead_id=closed_id,
                            pr_number=signal.pr_number,
                            head_sha=signal.head_sha,
                            triage_action=(
                                existing.triage_action if existing is not None else signal.deterministic_action
                            ),
                            status="suppressed",
                            meta=meta_out,
                            now=now,
                        )
                    updated.append(
                        {
                            "fingerprint": signal.fingerprint,
                            "bead_id": closed_id,
                            "action": "closed_bead_suppressed",
                            "closed_at_epoch": closed_ep,
                        }
                    )
                    continue

            flap_downgrade_info: dict[str, Any] | None = None
            flap_history_for_persist: list[dict[str, Any]] | None = None
            if (
                not already_tracked_open
                and signal.fingerprint.startswith("kube-alert:")
                and cfg.flap_window_s > 0.0
                and cfg.flap_cooldown_s > 0.0
                and signal.repo_root in open_beads_ok_repos
            ):
                prior_alert_items: list[KubeWatchItem] = []
                seen_alert_fps: set[str] = set()
                if existing is not None:
                    prior_alert_items.append(existing)
                    seen_alert_fps.add(existing.fingerprint)
                if cond_key:
                    for pitem in prior_condition_items.get(cond_key, []):
                        if pitem.fingerprint not in seen_alert_fps:
                            prior_alert_items.append(pitem)
                            seen_alert_fps.add(pitem.fingerprint)

                persisted_hist_entries: list[dict[str, Any]] = []
                persisted_bead_ids: set[str] = set()
                linked_bead_ids: set[str] = set()
                for pitem in prior_alert_items:
                    for hentry in _extract_recurrence_history(pitem.meta):
                        persisted_hist_entries.append(hentry)
                        if hentry["bead_id"]:
                            persisted_bead_ids.add(hentry["bead_id"])
                            linked_bead_ids.add(hentry["bead_id"])
                    if pitem.bead_id and pitem.bead_id not in repo_open_beads and pitem.bead_id not in active_issue_ids:
                        linked_bead_ids.add(pitem.bead_id)

                candidate_entries: list[dict[str, Any]] = list(persisted_hist_entries)
                skip_entries_extended: list[dict[str, Any]] = [
                    e
                    for e in persisted_hist_entries
                    if e["outcome"] == "operator_skipped"
                    and (now - float(e.get("skipped_at") or e["at"])) < skip_window_s
                ]

                repo_closed_beads = _ensure_repo_closed_beads(signal.repo_root, closed_fetch_window_s)
                closed_by_id = {cb.id: cb for cb in repo_closed_beads if cb.id}
                alert_linked_dup_id = ""

                for pitem in prior_alert_items:
                    pbid = (pitem.bead_id or "").strip()
                    if not pbid or pbid in repo_open_beads or pbid in active_issue_ids:
                        continue
                    c_issue = closed_by_id.get(pbid)
                    c_detail = _get_cached_detail(signal.repo_root, pbid) if c_issue is None else None
                    c_reason = (
                        c_issue.close_reason
                        if c_issue is not None
                        else (c_detail.close_reason if c_detail is not None else "")
                    ) or ""
                    c_desc = (
                        c_issue.description
                        if c_issue is not None
                        else (c_detail.description if c_detail is not None else "")
                    ) or ""
                    dup_match = _DUPLICATE_OF_RE.search(f"{c_reason} {c_desc}")
                    if dup_match:
                        canon_id = dup_match.group(1).strip()
                        if canon_id and (canon_id in repo_open_beads or canon_id in active_issue_ids):
                            alert_linked_dup_id = canon_id
                            break
                    c_ts_str = (
                        (c_issue.closed_at or c_issue.updated_at)
                        if c_issue is not None
                        else ((c_detail.closed_at or c_detail.updated_at) if c_detail is not None else "")
                    )
                    c_ts = parse_iso_timestamp(c_ts_str)
                    if c_ts is None:
                        pmeta = pitem.meta or {}
                        for ts_key in ("closed_at_epoch", "verified_cleared_epoch"):
                            raw_ts = pmeta.get(ts_key)
                            if raw_ts is not None:
                                try:
                                    cand_ts = float(raw_ts)
                                    if cand_ts > 0.0:
                                        c_ts = cand_ts
                                        break
                                except (TypeError, ValueError):
                                    pass
                    if c_ts is None and pitem.resolved_at is not None and float(pitem.resolved_at) > 0.0:
                        c_ts = float(pitem.resolved_at)
                    if c_ts is None and pitem.status == "open" and pbid not in persisted_bead_ids:
                        c_ts = now
                    if c_ts is not None and c_ts > 0.0 and (now - c_ts) < cfg.flap_window_s:
                        outcome = "auto_closed" if "verified cleared" in c_reason.lower() else "closed"
                        candidate_entries.append(
                            {
                                "bead_id": pbid,
                                "at": c_ts,
                                "outcome": outcome,
                                "fingerprint": pitem.fingerprint,
                                "detail": c_reason[:120],
                            }
                        )

                sig_fp_low = signal.fingerprint.lower()
                sig_title_clean = _strip_kube_watch_prefix(signal.title)
                sig_title_low = sig_title_clean.lower()
                sig_title_norm = normalize_issue_title_key(sig_title_clean) if sig_title_clean else ""

                if not alert_linked_dup_id:
                    for cb in repo_closed_beads:
                        cb_desc = cb.description or ""
                        cb_title = cb.title or ""
                        cb_title_clean = _strip_kube_watch_prefix(cb_title)
                        cb_ck_match = False
                        if cond_key:
                            fp_m = _FINGERPRINT_LINE_RE.search(cb_desc)
                            if fp_m:
                                parsed_cb_fp = parse_alert_fingerprint(fp_m.group(1))
                                if parsed_cb_fp:
                                    cb_ck = canonical_alert_condition_key(
                                        cluster=parsed_cb_fp["cluster"],
                                        alertname=parsed_cb_fp["alertname"],
                                        namespace=parsed_cb_fp["namespace"],
                                        target=parsed_cb_fp["target"],
                                        source_type=signal.source_type,
                                        title=cb_title,
                                        summary=cb_desc,
                                    )
                                    cb_ck_match = cb_ck == cond_key
                        matches_sig = (
                            sig_fp_low in cb_desc.lower()
                            or cb_ck_match
                            or cb_title_clean.lower() == sig_title_low
                            or (bool(sig_title_norm) and normalize_issue_title_key(cb_title_clean) == sig_title_norm)
                        )
                        if not matches_sig:
                            continue
                        dup_match = _DUPLICATE_OF_RE.search(f"{cb.close_reason or ''} {cb_desc}")
                        if dup_match:
                            canon_id = dup_match.group(1).strip()
                            if canon_id and (canon_id in repo_open_beads or canon_id in active_issue_ids):
                                alert_linked_dup_id = canon_id
                                break
                        cb_ts = parse_iso_timestamp(cb.closed_at or cb.updated_at)
                        if cb_ts is not None and cb_ts > 0.0 and (now - cb_ts) < cfg.flap_window_s:
                            linked_bead_ids.add(cb.id)
                            cb_reason = cb.close_reason or ""
                            outcome = "auto_closed" if "verified cleared" in cb_reason.lower() else "closed"
                            candidate_entries.append(
                                {
                                    "bead_id": cb.id,
                                    "at": cb_ts,
                                    "outcome": outcome,
                                    "fingerprint": signal.fingerprint,
                                    "detail": cb_reason[:120],
                                }
                            )

                if alert_linked_dup_id:
                    seen_bead_ids.add(alert_linked_dup_id)
                    if cond_key:
                        open_condition_beads[cond_key] = alert_linked_dup_id
                    if not dry_run:
                        meta_out = {
                            **(existing.meta if existing is not None else {}),
                            "last_summary": signal.summary,
                            "linked_duplicate_of": alert_linked_dup_id,
                        }
                        if cond_key:
                            meta_out["condition_key"] = cond_key
                        meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                        self.ledger.upsert_kube_watch_item(
                            fingerprint=signal.fingerprint,
                            source_type=signal.source_type,
                            cluster=signal.cluster,
                            repo_name=signal.repo_name,
                            repo_root=signal.repo_root,
                            title=signal.title,
                            severity=signal.severity,
                            bead_id=alert_linked_dup_id,
                            pr_number=signal.pr_number,
                            head_sha=signal.head_sha,
                            triage_action=(
                                existing.triage_action if existing is not None else signal.deterministic_action
                            ),
                            status="open",
                            meta=meta_out,
                            now=now,
                        )
                    updated.append(
                        {
                            "fingerprint": signal.fingerprint,
                            "bead_id": alert_linked_dup_id,
                            "action": "closed_duplicate_linked",
                        }
                    )
                    continue

                for bid in list(linked_bead_ids):
                    for ln in cancelled_lanes_by_issue.get(bid, []):
                        ln_ts = float(ln.completed_at or ln.updated_at or 0.0)
                        if ln_ts > 0.0 and (now - ln_ts) < cfg.flap_window_s:
                            ln_outcome = (
                                "prerequisite_parked"
                                if str(ln.failure_category or "").strip() == "prerequisite_parked"
                                else "cancelled"
                            )
                            candidate_entries.append(
                                {
                                    "bead_id": bid,
                                    "at": ln_ts,
                                    "outcome": ln_outcome,
                                    "fingerprint": signal.fingerprint,
                                    "detail": str(ln.failure_category or ln.blocker_summary or "")[:120],
                                }
                            )

                active_manual_snooze_until = 0.0
                active_manual_snooze_bead = ""
                for bid in list(linked_bead_ids):
                    t_rec = triage_by_issue.get(bid)
                    if t_rec is None or t_rec.verdict != "manual_decision":
                        continue
                    if _is_temporary_auto_admission_triage(t_rec):
                        continue
                    t_ts = float(t_rec.triaged_at or 0.0)
                    t_reason = str(t_rec.reason or "")
                    if t_reason.startswith("operator_skipped:"):
                        t_dec_id = t_reason.split(":", 1)[1].strip()
                        skip_entry = {
                            "bead_id": bid,
                            "at": t_ts,
                            "skipped_at": t_ts,
                            "outcome": "operator_skipped",
                            "fingerprint": signal.fingerprint,
                            "detail": t_dec_id,
                        }
                        if t_ts > 0.0 and (now - t_ts) < cfg.flap_window_s:
                            candidate_entries.append(skip_entry)
                        if t_ts > 0.0 and (now - t_ts) < skip_window_s:
                            skip_entries_extended.append(skip_entry)
                    else:
                        if t_ts > 0.0 and (now - t_ts) < cfg.flap_window_s:
                            candidate_entries.append(
                                {
                                    "bead_id": bid,
                                    "at": t_ts,
                                    "outcome": "manual_decision_snoozed",
                                    "fingerprint": signal.fingerprint,
                                    "detail": t_reason[:120],
                                }
                            )
                    t_snooze_until = float(t_rec.snooze_until or 0.0)
                    if t_snooze_until > now and t_snooze_until > active_manual_snooze_until:
                        active_manual_snooze_until = t_snooze_until
                        active_manual_snooze_bead = bid

                for ev in operator_skip_events:
                    ev_payload = ev.payload if isinstance(ev.payload, Mapping) else {}
                    ev_packet = ev_payload.get("packet") if isinstance(ev_payload.get("packet"), Mapping) else {}
                    ev_issue_id = str(ev_payload.get("issue_id") or ev_packet.get("issue_id") or "").strip()
                    ev_title = _strip_kube_watch_prefix(
                        str(ev_payload.get("title") or ev_packet.get("title") or "")
                    )
                    ev_decision_id = str(ev_payload.get("decision_id") or ev_packet.get("decision_id") or "").strip()
                    ev_search = " ".join(
                        [
                            str(ev_payload.get("decision") or ""),
                            str(ev_payload.get("title") or ""),
                            str(ev_packet.get("title") or ""),
                            str(ev_packet.get("decision") or ""),
                        ]
                    ).lower()
                    ev_match = (
                        (bool(ev_issue_id) and ev_issue_id in linked_bead_ids)
                        or (
                            bool(ev_title)
                            and (
                                ev_title.lower() == sig_title_low
                                or (bool(sig_title_norm) and normalize_issue_title_key(ev_title) == sig_title_norm)
                            )
                        )
                        or (sig_fp_low in ev_search)
                    )
                    if not ev_match:
                        continue
                    ev_ts = float(ev.created_at or 0.0)
                    if ev_ts <= 0.0:
                        continue
                    skip_entry = {
                        "bead_id": ev_issue_id,
                        "at": ev_ts,
                        "skipped_at": ev_ts,
                        "outcome": "operator_skipped",
                        "fingerprint": signal.fingerprint,
                        "detail": ev_decision_id,
                    }
                    if (now - ev_ts) < cfg.flap_window_s:
                        candidate_entries.append(skip_entry)
                    if (now - ev_ts) < skip_window_s:
                        skip_entries_extended.append(skip_entry)

                if existing is not None:
                    ex_meta = existing.meta or {}
                    raw_ex_skip = ex_meta.get("operator_skipped_at")
                    if raw_ex_skip is not None:
                        try:
                            ex_skip_ts = float(raw_ex_skip)
                        except (TypeError, ValueError):
                            ex_skip_ts = 0.0
                        if ex_skip_ts > 0.0:
                            ex_skip_dec = str(ex_meta.get("operator_skip_decision_id") or "").strip()
                            ex_skip_bead = str(ex_meta.get("operator_skip_bead_id") or "").strip()
                            already_in_hist = any(
                                e["outcome"] == "operator_skipped"
                                and (
                                    (ex_skip_dec and e["detail"] == ex_skip_dec)
                                    or (
                                        ex_skip_bead
                                        and e["bead_id"] == ex_skip_bead
                                        and abs(float(e.get("skipped_at") or e["at"]) - ex_skip_ts) <= 1.0
                                    )
                                    or (
                                        not ex_skip_dec
                                        and not ex_skip_bead
                                        and abs(float(e.get("skipped_at") or e["at"]) - ex_skip_ts) <= 1.0
                                    )
                                )
                                for e in persisted_hist_entries
                            )
                            if not already_in_hist:
                                ex_skip_entry = {
                                    "bead_id": ex_skip_bead,
                                    "at": ex_skip_ts,
                                    "skipped_at": ex_skip_ts,
                                    "outcome": "operator_skipped",
                                    "fingerprint": existing.fingerprint,
                                    "detail": ex_skip_dec,
                                }
                                if (now - ex_skip_ts) < cfg.flap_window_s:
                                    candidate_entries.append(ex_skip_entry)
                                if (now - ex_skip_ts) < skip_window_s:
                                    skip_entries_extended.append(ex_skip_entry)

                merged_history = _merge_recurrence_entries(
                    candidate_entries,
                    now=now,
                    retention_s=cfg.flap_window_s,
                )
                recurrence_count = len(merged_history)
                latest_at = max((float(e["at"]) for e in merged_history), default=0.0)
                latest_skip_at = max(
                    (
                        float(e.get("skipped_at") or e.get("at") or 0.0)
                        for e in skip_entries_extended
                        if e["outcome"] == "operator_skipped"
                    ),
                    default=0.0,
                )
                prior_bead_ids = [
                    str(e["bead_id"]) for e in merged_history if str(e.get("bead_id") or "").strip()
                ][:5]
                flap_history_for_persist = merged_history

                def _suppress_alert(action: str, reason: str, cooldown_until: float, bead_id_ref: str) -> None:
                    if not dry_run:
                        meta_out = {
                            **(existing.meta if existing is not None else {}),
                            "last_summary": signal.summary,
                            "suppression_reason": reason,
                            "recurrence_count": recurrence_count,
                            "flap_cooldown_until": cooldown_until,
                            "recurrence_history": merged_history,
                        }
                        if cond_key:
                            meta_out["condition_key"] = cond_key
                        meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                        self.ledger.upsert_kube_watch_item(
                            fingerprint=signal.fingerprint,
                            source_type=signal.source_type,
                            cluster=signal.cluster,
                            repo_name=signal.repo_name,
                            repo_root=signal.repo_root,
                            title=signal.title,
                            severity=signal.severity,
                            bead_id=bead_id_ref,
                            pr_number=signal.pr_number,
                            head_sha=signal.head_sha,
                            triage_action=(
                                existing.triage_action if existing is not None else signal.deterministic_action
                            ),
                            status="suppressed",
                            meta=meta_out,
                            now=now,
                        )
                    updated.append(
                        {
                            "fingerprint": signal.fingerprint,
                            "bead_id": bead_id_ref,
                            "action": action,
                            "suppression_reason": reason,
                            "recurrence_count": recurrence_count,
                            "flap_cooldown_until": cooldown_until,
                        }
                    )

                ref_bead_id = prior_bead_ids[0] if prior_bead_ids else (existing.bead_id if existing is not None else "")
                if latest_skip_at > 0.0 and (now - latest_skip_at) < cfg.flap_cooldown_s:
                    skip_cooldown_until = latest_skip_at + cfg.flap_cooldown_s
                    if cfg.flap_action == "suppress":
                        _suppress_alert("operator_skip_suppressed", "operator_skip_cooldown", skip_cooldown_until, ref_bead_id)
                        continue
                    flap_downgrade_info = {
                        "reason": "operator_skip_downgrade",
                        "recurrence_count": max(1, recurrence_count),
                        "window_s": cfg.flap_window_s,
                        "cooldown_s": cfg.flap_cooldown_s,
                        "prior_bead_ids": prior_bead_ids,
                    }
                elif active_manual_snooze_until > now:
                    if cfg.flap_action == "suppress":
                        _suppress_alert(
                            "triage_snoozed",
                            "manual_decision_snooze",
                            active_manual_snooze_until,
                            active_manual_snooze_bead or ref_bead_id,
                        )
                        continue
                    flap_downgrade_info = {
                        "reason": "manual_decision_downgrade",
                        "recurrence_count": max(1, recurrence_count),
                        "window_s": cfg.flap_window_s,
                        "cooldown_s": cfg.flap_cooldown_s,
                        "prior_bead_ids": prior_bead_ids,
                    }
                elif recurrence_count >= cfg.flap_threshold and signal.severity != "critical":
                    if latest_at > 0.0 and (now - latest_at) < cfg.flap_cooldown_s:
                        flap_cooldown_until = latest_at + cfg.flap_cooldown_s
                        if cfg.flap_action == "suppress":
                            _suppress_alert("flapping_suppressed", "flapping_cooldown", flap_cooldown_until, ref_bead_id)
                            continue
                        flap_downgrade_info = {
                            "reason": "flapping_downgrade",
                            "recurrence_count": recurrence_count,
                            "window_s": cfg.flap_window_s,
                            "cooldown_s": cfg.flap_cooldown_s,
                            "prior_bead_ids": prior_bead_ids,
                        }
                    else:
                        flap_downgrade_info = {
                            "reason": "flapping_post_cooldown",
                            "recurrence_count": recurrence_count,
                            "window_s": cfg.flap_window_s,
                            "cooldown_s": cfg.flap_cooldown_s,
                            "prior_bead_ids": prior_bead_ids,
                        }

            if not already_tracked_open and jev is not None and cfg.use_jev and repo_open_beads:
                sem_pool = [
                    (
                        b.id,
                        b.title,
                        (
                            bead_detail_cache[(signal.repo_root, b.id)].description
                            if (signal.repo_root, b.id) in bead_detail_cache
                            and bead_detail_cache[(signal.repo_root, b.id)] is not None
                            else b.description
                        ),
                    )
                    for b in repo_open_beads.values()
                ]
                sem_cands = select_semantic_dedupe_candidates(
                    f"{signal.title} {signal.summary}",
                    sem_pool,
                    max_candidates=5,
                )
                if sem_cands:
                    try:
                        sem_res = jev.gate11_semantic_dedupe(
                            incoming={
                                "fingerprint": signal.fingerprint,
                                "source_type": signal.source_type,
                                "cluster": signal.cluster,
                                "title": signal.title,
                                "summary": signal.summary,
                            },
                            candidates=sem_cands,
                            repo=signal.repo_name,
                        )
                        if sem_res.decision.get("is_duplicate"):
                            canon_id = str(sem_res.decision.get("canonical_id") or "").strip()
                            if canon_id and canon_id in repo_open_beads:
                                seen_bead_ids.add(canon_id)
                                if cond_key:
                                    open_condition_beads.setdefault(cond_key, canon_id)
                                if not dry_run:
                                    meta_out = {
                                        **(existing.meta if existing is not None else {}),
                                        "last_summary": signal.summary,
                                        "semantic_dedupe": sem_res.to_dict(),
                                    }
                                    if cond_key:
                                        meta_out["condition_key"] = cond_key
                                    meta_out = _preserve_recurrence_meta(existing, meta_out, now=now, retention_s=recurrence_retention_s)
                                    self.ledger.upsert_kube_watch_item(
                                        fingerprint=signal.fingerprint,
                                        source_type=signal.source_type,
                                        cluster=signal.cluster,
                                        repo_name=signal.repo_name,
                                        repo_root=signal.repo_root,
                                        title=signal.title,
                                        severity=signal.severity,
                                        bead_id=canon_id,
                                        pr_number=signal.pr_number,
                                        head_sha=signal.head_sha,
                                        triage_action=existing.triage_action if existing is not None else signal.deterministic_action,
                                        status="open",
                                        meta=meta_out,
                                        now=now,
                                    )
                                updated.append({"fingerprint": signal.fingerprint, "bead_id": canon_id, "action": "jev_semantic_deduped"})
                                continue
                    except Exception:
                        pass

            if not already_tracked_open and signal.repo_root not in open_beads_ok_repos:
                err_msg = open_beads_errors_by_repo.get(signal.repo_root) or "open_beads_unavailable"
                updated.append(
                    {
                        "fingerprint": signal.fingerprint,
                        "action": "skipped_bead_list_error",
                        "error": err_msg,
                    }
                )
                continue

            if len(created) >= cfg.max_beads_per_tick and not already_tracked_open:
                updated.append(
                    {
                        "fingerprint": signal.fingerprint,
                        "action": "deferred_cap",
                        "triage_action": signal.deterministic_action,
                    }
                )
                continue

            triage_action, jev_meta = self._evaluate_signal(cfg, signal, jev=jev)
            if flap_downgrade_info is not None and triage_action != "escalate_human":
                triage_action = "propose"
            flash_text = ""
            flash_model = ""
            flash_meta: dict[str, Any] = {}
            if flash is not None and cfg.use_flash:
                flash_text, flash_model, flash_meta = _enrich_with_flash(flash, signal, triage_action)

            bead_labels = list(signal.labels)
            auto_labeled = triage_action in ("auto_spawn", "auto_spawn_renovate")
            if flap_downgrade_info is not None:
                auto_labeled = False
                bead_labels = [lbl for lbl in bead_labels if lbl != cfg.auto_spawn_label]
            if auto_labeled and cfg.auto_spawn_label not in bead_labels:
                bead_labels.append(cfg.auto_spawn_label)

            description, acceptance = _format_bead_description(
                signal,
                triage_action=triage_action,
                jev_meta=jev_meta,
                flash_text=flash_text,
                flash_model=flash_model,
                flap_info=flap_downgrade_info,
            )

            if dry_run:
                dry_entry: dict[str, Any] = {
                    "fingerprint": signal.fingerprint,
                    "source_type": signal.source_type,
                    "repo": signal.repo_name,
                    "title": signal.title,
                    "priority": signal.priority,
                    "triage_action": triage_action,
                    "auto_labeled": auto_labeled,
                    "labels": bead_labels,
                    "jev": jev_meta,
                    "flash": flash_meta,
                    "dry_run": True,
                }
                if flap_downgrade_info is not None:
                    dry_entry["flap_downgrade"] = flap_downgrade_info
                created.append(dry_entry)
                continue

            bead_id = existing.bead_id if already_tracked_open and existing is not None else ""
            if not bead_id:
                try:
                    created_issue = self._create_bead(
                        signal.repo_root,
                        signal.title,
                        description=description,
                        priority=signal.priority,
                        acceptance=acceptance,
                        labels=bead_labels,
                        actor="factory-kube-watch",
                    )
                    bead_id = created_issue.id
                    repo_open_beads[bead_id] = created_issue
                    open_titles_by_repo[signal.repo_root][created_issue.title.strip().lower()] = bead_id
                    nk_created = normalize_issue_title_key(created_issue.title)
                    if nk_created:
                        open_norm_titles_by_repo[signal.repo_root].setdefault(nk_created, bead_id)
                    dirty_dolt_repos.add(signal.repo_root)
                except Exception as exc:
                    errors.append(f"create_bead:{signal.fingerprint}:{exc}")
                    continue

            if bead_id:
                seen_bead_ids.add(bead_id)
                if cond_key:
                    open_condition_beads[cond_key] = bead_id
            meta_created: dict[str, Any] = {
                "reason": signal.reason,
                "auto_labeled": auto_labeled,
                "jev": jev_meta,
                "flash": flash_meta,
            }
            if cond_key:
                meta_created["condition_key"] = cond_key
            if flap_downgrade_info is not None:
                meta_created["flap_downgrade"] = flap_downgrade_info
                meta_created["recurrence_count"] = int(flap_downgrade_info.get("recurrence_count") or 0)
            if flap_history_for_persist is not None:
                meta_created["recurrence_history"] = flap_history_for_persist
            meta_created = _preserve_recurrence_meta(existing, meta_created, now=now, retention_s=recurrence_retention_s)
            self.ledger.upsert_kube_watch_item(
                fingerprint=signal.fingerprint,
                source_type=signal.source_type,
                cluster=signal.cluster,
                repo_name=signal.repo_name,
                repo_root=signal.repo_root,
                title=signal.title,
                severity=signal.severity,
                bead_id=bead_id,
                pr_number=signal.pr_number,
                head_sha=signal.head_sha,
                triage_action=triage_action,
                status="open",
                meta=meta_created,
                now=now,
            )
            self.ledger.record_event(
                "kube_watch_signal",
                {
                    "fingerprint": signal.fingerprint,
                    "source_type": signal.source_type,
                    "repo": signal.repo_name,
                    "bead_id": bead_id,
                    "triage_action": triage_action,
                    "auto_labeled": auto_labeled,
                },
            )
            created_entry: dict[str, Any] = {
                "fingerprint": signal.fingerprint,
                "source_type": signal.source_type,
                "repo": signal.repo_name,
                "bead_id": bead_id,
                "title": signal.title,
                "priority": signal.priority,
                "triage_action": triage_action,
                "auto_labeled": auto_labeled,
                "labels": bead_labels,
            }
            if flap_downgrade_info is not None:
                created_entry["flap_downgrade"] = flap_downgrade_info
            created.append(created_entry)

            if triage_action == "escalate_human":
                escalated.append({"fingerprint": signal.fingerprint, "bead_id": bead_id, "title": signal.title})
                if self._notify_human is not None:
                    try:
                        body = f"Bead: {bead_id} ({signal.repo_name})\n{flash_text or signal.summary}"
                        self._notify_human(signal.title, body[:500])
                    except Exception as exc:
                        errors.append(f"notify:{signal.fingerprint}:{exc}")

        if not dry_run and cfg.sync_dolt:
            for rpath in sorted(dirty_dolt_repos):
                _best_effort_dolt_sync(Path(rpath), "push")

        resolved: list[dict[str, Any]] = []
        alerts_resolved: list[dict[str, Any]] = []
        beads_auto_closed: list[dict[str, Any]] = []
        if not dry_run:
            checked_at = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            auto_close_dirty_repos: set[str] = set()
            for item in self.ledger.list_kube_watch_items(status="open"):
                if item.fingerprint in seen_fingerprints:
                    continue
                item_ck = _item_condition_key(item)
                if item_ck and item_ck in seen_condition_keys:
                    continue
                if item.bead_id and item.bead_id in seen_bead_ids:
                    continue
                can_resolve = False
                is_alert_origin = False
                if item.source_type in ("alertmanager", "version_freshness") and item.cluster in ok_alert_clusters:
                    can_resolve = True
                    is_alert_origin = True
                elif item.source_type == "cve_lever" and item.fingerprint.startswith("kube-alert:") and item.cluster in ok_alert_clusters:
                    can_resolve = True
                    is_alert_origin = True
                elif item.source_type == "renovate_pr":
                    pr_repo = item.fingerprint.removeprefix("renovate:").split("#", 1)[0]
                    if pr_repo in ok_renovate_repos:
                        can_resolve = True
                elif item.source_type == "cve_lever" and cve_ok and item.fingerprint.startswith("kube-cve-"):
                    can_resolve = True

                if can_resolve:
                    meta_update: dict[str, Any] | None = None
                    clear_evidence = ""
                    if is_alert_origin:
                        active_cnt = active_alert_counts_by_cluster.get(item.cluster, 0)
                        clear_evidence = (
                            f"Alertmanager on {item.cluster} checked at {checked_at}: "
                            f"{active_cnt} active non-ignored alerts, {item.fingerprint} cleared"
                        )
                        meta_update = {
                            "verified_cleared_at": checked_at,
                            "verified_cleared_epoch": now,
                            "verified_cleared_evidence": clear_evidence,
                        }
                    marked = self.ledger.mark_kube_watch_resolved(item.fingerprint, now=now, meta_update=meta_update)
                    if marked is not None:
                        resolved.append({"fingerprint": item.fingerprint, "bead_id": item.bead_id})
                        if (
                            cfg.auto_close_resolved_alerts
                            and item.source_type == "alertmanager"
                            and item.severity != "critical"
                            and item.bead_id
                            and item.bead_id not in active_issue_ids
                            and item.repo_root
                        ):
                            _ensure_repo_beads(item.repo_root)
                            if item.bead_id in open_beads_by_repo.get(item.repo_root, {}):
                                close_reason = f"Verified cleared on {item.cluster} at {checked_at}: {clear_evidence}"
                                try:
                                    self._close_bead(item.repo_root, item.bead_id, reason=close_reason, push_dolt=False)
                                    auto_close_dirty_repos.add(item.repo_root)
                                    merged_hist = _merge_recurrence_entries(
                                        _extract_recurrence_history(marked.meta),
                                        [
                                            {
                                                "bead_id": item.bead_id,
                                                "at": now,
                                                "outcome": "auto_closed",
                                                "fingerprint": item.fingerprint,
                                                "detail": "tick_auto_close",
                                            }
                                        ],
                                        now=now,
                                        retention_s=max(cfg.flap_window_s, cfg.flap_cooldown_s),
                                    )
                                    self.ledger.update_kube_watch_item_meta(
                                        item.fingerprint,
                                        {
                                            "recurrence_history": merged_hist,
                                            "closed_at_epoch": now,
                                            "closed_bead_id": item.bead_id,
                                        },
                                    )
                                    repo_name = item.repo_name or Path(item.repo_root).name
                                    dkey = canonical_dedupe_key("", repo=repo_name, issue_id=item.bead_id)
                                    self.ledger.upsert_proactive_triage(
                                        dedupe_key=dkey,
                                        issue_id=item.bead_id,
                                        repo=repo_name,
                                        verdict="stale",
                                        reason=f"verified_cleared:{item.cluster}:{item.fingerprint}",
                                        evidence=clear_evidence,
                                        now=now,
                                    )
                                    self.ledger.resolve_proactive_proposals(
                                        issue_id=item.bead_id,
                                        status="closed",
                                        verdict="stale",
                                        reason=clear_evidence,
                                        now=now,
                                    )
                                    beads_auto_closed.append(
                                        {
                                            "fingerprint": item.fingerprint,
                                            "bead_id": item.bead_id,
                                            "checked_at": checked_at,
                                            "evidence": clear_evidence,
                                        }
                                    )
                                except Exception as exc:
                                    errors.append(f"auto_close:{item.bead_id}:{exc}")

            if cfg.sync_dolt and auto_close_dirty_repos:
                for rpath in sorted(auto_close_dirty_repos):
                    _best_effort_dolt_sync(Path(rpath), "push")

            open_kube_alerts = [
                a for a in self.ledger.list_alerts(open_only=True) if a.source == "kube_watch"
            ]
            if open_kube_alerts:
                all_watch_items = self.ledger.list_kube_watch_items(status=None, limit=500)
                items_by_bead: dict[str, list[KubeWatchItem]] = {}
                items_by_title: dict[str, list[KubeWatchItem]] = {}
                for wi in all_watch_items:
                    if wi.bead_id:
                        items_by_bead.setdefault(wi.bead_id, []).append(wi)
                    if wi.title:
                        items_by_title.setdefault(wi.title.strip().lower(), []).append(wi)

                default_kube_root = str(Path(cfg.kube_repo).expanduser().resolve())
                default_kube_name = Path(default_kube_root).name

                for alert in open_kube_alerts:
                    matched_items: list[KubeWatchItem] = []
                    if alert.issue_id and alert.issue_id in items_by_bead:
                        matched_items = items_by_bead[alert.issue_id]
                    elif alert.title and alert.title.strip().lower() in items_by_title:
                        matched_items = items_by_title[alert.title.strip().lower()]

                    resolved_by = ""
                    if matched_items and all(wi.status == "resolved" for wi in matched_items):
                        resolved_by = "kube_watch_resolved"
                    elif alert.issue_id and alert.issue_id not in active_issue_ids:
                        repo_root = (alert.repo_path or "").strip()
                        if not repo_root:
                            for wi in matched_items:
                                if wi.repo_root:
                                    repo_root = wi.repo_root
                                    break
                        if not repo_root and (not alert.repo or alert.repo == default_kube_name):
                            repo_root = default_kube_root
                        if repo_root:
                            _ensure_repo_beads(repo_root)
                            if repo_root in open_beads_ok_repos and alert.issue_id not in open_beads_by_repo.get(repo_root, {}):
                                resolved_by = "bead_closed"

                    if resolved_by:
                        cnt = self.ledger.resolve_alerts(
                            alert_id=alert.alert_id,
                            source="kube_watch",
                            resolved_by=resolved_by,
                            now=now,
                        )
                        if cnt:
                            alerts_resolved.append(
                                {
                                    "alert_id": alert.alert_id,
                                    "issue_id": alert.issue_id,
                                    "resolved_by": resolved_by,
                                }
                            )

        return {
            "skipped": False,
            "mode": cfg.mode,
            "polled_sources": polled_sources,
            "signals_seen": len(all_signals),
            "created": created,
            "updated": updated,
            "escalated": escalated,
            "resolved": resolved,
            "alerts_resolved": alerts_resolved,
            "beads_auto_closed": beads_auto_closed,
            "errors": errors,
        }
