"""Read-only Kubernetes alert, CVE lever, and Forgejo Renovate PR watcher for Factory HQ.

Produces deduplicated Beads and routes safe mechanical updates (starting with
strict-merge2 Renovate PRs) to Proactive via the configured `auto_spawn_label`,
while escalating critical cluster/infra/data alerts to the human operator.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from .beads import BeadIssue, create_bead, list_open_beads
from .forgejo_pr import (
    ForgejoAPIError,
    ForgejoClient,
    load_forgejo_token,
    parse_forgejo_remote,
)
from .jev_questions import FactoryJevRouter
from .ledger import FactoryLedger, KubeWatchItem, LaneRecord
from .llm_router import FlashRouter, load_flash_providers_from_config
from .proactive import DEFAULT_AUTO_SPAWN_LABEL, TERMINAL_LANE_STATUSES
from .releases import load_deploy_targets_config

VALID_KUBE_WATCH_MODES: frozenset[str] = frozenset({"propose", "propose_and_renovate", "auto_safe"})

DEFAULT_ALERT_POLL_S = 300.0
DEFAULT_RENOVATE_POLL_S = 600.0
DEFAULT_CVE_POLL_S = 21600.0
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
_CVE_ALERT_RE = re.compile(
    r"^(Harbor.*Vulnerabilit|CriticalVulnerabilities|HighVulnerabilityCount)"
)
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")
_TO_VERSION_RE = re.compile(
    r"(?:from\s+)?v?(\d+\.\d+(?:\.\d+)?)\s*(?:->|→|to)\s*v?(\d+\.\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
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
    flash_providers: tuple[dict[str, Any], ...] = ()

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
            "flash_providers": list(self.flash_providers),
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
    for repo_name in sorted(targets.keys()):
        candidates.append(base_code / repo_name)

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

    raw_fp = data.get("flash_providers")
    flash_providers = tuple(dict(x) for x in raw_fp if isinstance(x, Mapping)) if isinstance(raw_fp, list) else ()

    return KubeWatchConfig(
        enabled=enabled,
        paused=paused,
        mode=mode,
        auto_spawn_label=str(data.get("auto_spawn_label") or DEFAULT_AUTO_SPAWN_LABEL).strip() or DEFAULT_AUTO_SPAWN_LABEL,
        kube_repo=str(data.get("kube_repo") or "~/code/kube-lvl47").strip() or "~/code/kube-lvl47",
        clusters=_norm_str_tuple(data.get("clusters"), ("bay", "vas")),
        alertmanager_namespace=str(data.get("alertmanager_namespace") or DEFAULT_ALERTMANAGER_NAMESPACE).strip() or DEFAULT_ALERTMANAGER_NAMESPACE,
        alertmanager_service=str(data.get("alertmanager_service") or DEFAULT_ALERTMANAGER_SERVICE).strip() or DEFAULT_ALERTMANAGER_SERVICE,
        alert_poll_interval_s=_flt("alert_poll_interval_s", DEFAULT_ALERT_POLL_S, 30.0),
        renovate_poll_interval_s=_flt("renovate_poll_interval_s", DEFAULT_RENOVATE_POLL_S, 60.0),
        cve_poll_interval_s=_flt("cve_poll_interval_s", DEFAULT_CVE_POLL_S, 300.0),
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
        flash_providers=flash_providers,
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
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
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


def collect_alertmanager_signals(
    cfg: KubeWatchConfig,
    *,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[WatchSignal], list[str], list[str]]:
    """Query Alertmanager v2 API on configured clusters via read-only `kubectl get --raw`.

    Returns `(signals, ok_clusters, errors)`.
    """
    run = kubectl_runner or (lambda args: _default_cmd_runner(["kubectl", *args], timeout=15.0))
    kube_root = str(Path(cfg.kube_repo).expanduser().resolve())
    kube_name = Path(kube_root).name
    kube_base_sha = _repo_head_short(kube_root)
    ignored = set(cfg.ignored_alerts)
    critical_human = set(cfg.critical_human_alerts)
    raw_path = (
        f"/api/v1/namespaces/{cfg.alertmanager_namespace}/services/"
        f"{cfg.alertmanager_service}/proxy/api/v2/alerts"
        "?active=true&silenced=false&inhibited=false"
    )

    signals: list[WatchSignal] = []
    ok_clusters: list[str] = []
    errors: list[str] = []
    seen_fps: set[str] = set()

    for cluster in cfg.clusters:
        args = ["--context", cluster, f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}", "get", "--raw", raw_path]
        try:
            proc = run(args)
        except Exception as exc:
            errors.append(f"alertmanager:{cluster}:{exc}")
            continue
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[-1][:180]
            errors.append(f"alertmanager:{cluster}:{err}")
            continue
        try:
            alerts = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            errors.append(f"alertmanager:{cluster}:invalid JSON ({exc})")
            continue
        if not isinstance(alerts, list):
            errors.append(f"alertmanager:{cluster}:unexpected payload type")
            continue

        ok_clusters.append(cluster)
        for alert in alerts:
            if not isinstance(alert, Mapping):
                continue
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
                priority = 1 if severity == "critical" else 2
                det_action = "propose"
                force_human = False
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

            signals.append(
                WatchSignal(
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
            )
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

    for lever in levers[:15]:
        if not isinstance(lever, Mapping):
            continue
        pkg = str(lever.get("package") or lever.get("pkg") or "").strip()
        fix_ver = str(lever.get("fix_version") or lever.get("fixed_version") or "").strip()
        if not pkg or not fix_ver:
            continue
        crit = int(lever.get("critical") or 0)
        high = int(lever.get("high") or 0)
        images = lever.get("images") if isinstance(lever.get("images"), list) else []
        if crit + high <= 0:
            continue
        fp = f"kube-cve-lever:{pkg}:{fix_ver}"
        sev = "critical" if crit > 0 else "warning"
        prio = 1 if crit > 0 else 2
        signals.append(
            WatchSignal(
                fingerprint=fp,
                source_type="cve_lever",
                cluster="bay",
                repo_name=kube_name,
                repo_root=kube_root,
                title=f"[cve-lever] Bump {pkg} -> {fix_ver} ({crit}C/{high}H across {len(images) or '?'} imgs)"[:140],
                summary=f"Fixable vulnerability lever: {pkg} -> {fix_ver} (Critical={crit}, High={high}, images={len(images)}).",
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


def collect_renovate_pr_signals(
    cfg: KubeWatchConfig,
    *,
    client_factory: Callable[[str], ForgejoClient] | None = None,
) -> tuple[list[WatchSignal], list[str], list[str]]:
    """Inspect open `renovate/*` PRs across configured Forgejo repos using strict-merge2 checks."""
    if not cfg.renovate_repos:
        return [], [], []

    def _default_factory(api_base: str) -> ForgejoClient:
        token = load_forgejo_token()
        return ForgejoClient(api_base, token, timeout=30.0)

    make_client = client_factory or _default_factory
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

            try:
                raw_statuses = client.list_commit_statuses(target.repo, head_sha) if head_sha else []
            except Exception as exc:
                errors.append(f"renovate:{target.repo}#{pr_number}:statuses:{exc}")
                raw_statuses = []

            strict = evaluate_raw_statuses_strict(raw_statuses, required_contexts)

            try:
                files = client.list_pull_files(target.repo, pr_number)
                changed_paths = [str(f.get("filename") or "").strip() for f in files if f.get("filename")]
            except Exception:
                changed_paths = []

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


def _format_bead_description(
    signal: WatchSignal,
    *,
    triage_action: str,
    jev_meta: Mapping[str, Any] | None,
    flash_text: str,
    flash_model: str,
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
    try:
        subprocess.run(
            ["bd", "dolt", direction],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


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
        self._notify_human = notify_human_fn
        self._now = now_fn or time.time
        self._last_alert_poll: float = 0.0
        self._last_renovate_poll: float = 0.0
        self._last_cve_poll: float = 0.0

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
        ok_renovate_repos: set[str] = set()
        cve_ok = False

        if "alerts" in requested and cfg.watch_alerts and (force or now - self._last_alert_poll >= cfg.alert_poll_interval_s):
            self._last_alert_poll = now
            polled_sources.append("alerts")
            sigs, ok_c, errs = collect_alertmanager_signals(cfg, kubectl_runner=self.kubectl_runner)
            all_signals.extend(sigs)
            ok_alert_clusters.update(ok_c)
            errors.extend(errs)

        if "renovate" in requested and cfg.watch_renovate and (force or now - self._last_renovate_poll >= cfg.renovate_poll_interval_s):
            self._last_renovate_poll = now
            polled_sources.append("renovate")
            sigs, ok_r, errs = collect_renovate_pr_signals(cfg, client_factory=self.forgejo_client_factory)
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
        open_beads_ok_repos: set[str] = set()
        open_beads_errors_by_repo: dict[str, str] = {}
        pulled_repos: set[str] = set()
        dirty_dolt_repos: set[str] = set()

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

        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        escalated: list[dict[str, Any]] = []
        seen_fingerprints: set[str] = set()

        all_signals.sort(key=lambda s: (s.priority, s.fingerprint))

        for signal in all_signals:
            seen_fingerprints.add(signal.fingerprint)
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
                if not dry_run:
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
                        meta={**existing.meta, "last_summary": signal.summary},
                        now=now,
                    )
                updated.append({"fingerprint": signal.fingerprint, "bead_id": existing.bead_id, "action": "deduped"})
                continue

            existing_title_bead = open_titles_by_repo[signal.repo_root].get(signal.title.strip().lower(), "")
            if not already_tracked_open and existing_title_bead:
                if not dry_run:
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
                        meta={**(existing.meta if existing is not None else {}), "last_summary": signal.summary},
                        now=now,
                    )
                updated.append({"fingerprint": signal.fingerprint, "bead_id": existing_title_bead, "action": "title_deduped"})
                continue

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
            flash_text = ""
            flash_model = ""
            flash_meta: dict[str, Any] = {}
            if flash is not None and cfg.use_flash:
                flash_text, flash_model, flash_meta = _enrich_with_flash(flash, signal, triage_action)

            bead_labels = list(signal.labels)
            auto_labeled = triage_action in ("auto_spawn", "auto_spawn_renovate")
            if auto_labeled and cfg.auto_spawn_label not in bead_labels:
                bead_labels.append(cfg.auto_spawn_label)

            description, acceptance = _format_bead_description(
                signal,
                triage_action=triage_action,
                jev_meta=jev_meta,
                flash_text=flash_text,
                flash_model=flash_model,
            )

            if dry_run:
                created.append(
                    {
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
                )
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
                    dirty_dolt_repos.add(signal.repo_root)
                except Exception as exc:
                    errors.append(f"create_bead:{signal.fingerprint}:{exc}")
                    continue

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
                meta={
                    "reason": signal.reason,
                    "auto_labeled": auto_labeled,
                    "jev": jev_meta,
                    "flash": flash_meta,
                },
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
            created.append(
                {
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
            )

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
        if not dry_run:
            for item in self.ledger.list_kube_watch_items(status="open"):
                if item.fingerprint in seen_fingerprints:
                    continue
                can_resolve = False
                if item.source_type in ("alertmanager", "version_freshness") and item.cluster in ok_alert_clusters:
                    can_resolve = True
                elif item.source_type == "cve_lever" and item.fingerprint.startswith("kube-alert:") and item.cluster in ok_alert_clusters:
                    can_resolve = True
                elif item.source_type == "renovate_pr":
                    pr_repo = item.fingerprint.removeprefix("renovate:").split("#", 1)[0]
                    if pr_repo in ok_renovate_repos:
                        can_resolve = True
                elif item.source_type == "cve_lever" and cve_ok and item.fingerprint.startswith("kube-cve-"):
                    can_resolve = True

                if can_resolve:
                    marked = self.ledger.mark_kube_watch_resolved(item.fingerprint, now=now)
                    if marked is not None:
                        resolved.append({"fingerprint": item.fingerprint, "bead_id": item.bead_id})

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
            "errors": errors,
        }
