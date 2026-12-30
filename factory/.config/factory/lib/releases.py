"""Post-merge CI watcher, kube-lvl47 deploy trigger, and live Flux/pod rollout verifier."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .forgejo_pr import ForgejoAPIError, ForgejoClient, load_forgejo_token, parse_forgejo_remote
from .herdr_client import HerdrClient
from .kube_env import build_kubectl_env
from .ledger import DEFAULT_DB_PATH, FactoryLedger, ReleaseRecord, is_watch_running
from .repo_policy import resolve_repo_policy
from .ssh_mux import (
    DEFAULT_GIT_FETCH_TIMEOUT_S,
    DEFAULT_GIT_RETRY_ATTEMPTS,
    DEFAULT_GIT_RETRY_BACKOFF_S,
    run_git_with_transient_retry,
)

DEFAULT_DEPLOY_TARGETS_PATH = Path(__file__).resolve().parent.parent / "deploy-targets.json"
DEFAULT_KUBE_REPO = Path.home() / "code/kube-lvl47"
HIGH_RISK_DEPLOY_FLAGS: frozenset[str] = frozenset({"db-migration", "env-or-config"})
_DEV_STAGE_TOKENS: frozenset[str] = frozenset({"dev", "development", "staging", "stage", "test", "qa", "preview"})
_PROD_STAGE_TOKENS: frozenset[str] = frozenset({"prod", "production"})
DEFAULT_APPROVAL_REMINDER_SECONDS = 1800.0
APPROVAL_STALL_NOTIFY_PREFIX = "approve_stall:"


@dataclass(frozen=True)
class ReleasesConfig:
    """Operator-controlled auto-deploy & remediation policy persisted in `~/.config/factory/releases.json`."""

    auto_deploy_dev: bool = False
    auto_deploy_prod: bool = False
    bypass_risk_gates: bool = False
    auto_remediate_failures: bool = False
    approval_reminder_seconds: float = DEFAULT_APPROVAL_REMINDER_SECONDS
    auto_open_deployments: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_deploy_dev": bool(self.auto_deploy_dev),
            "auto_deploy_prod": bool(self.auto_deploy_prod),
            "bypass_risk_gates": bool(self.bypass_risk_gates),
            "auto_remediate_failures": bool(self.auto_remediate_failures),
            "approval_reminder_seconds": max(0.0, float(self.approval_reminder_seconds)),
            "auto_open_deployments": bool(self.auto_open_deployments),
        }


def default_releases_config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
    return base / "factory" / "releases.json"


def _parse_env_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def load_releases_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> ReleasesConfig:
    """Load `releases.json` with optional `FACTORY_AUTO_DEPLOY_*` environment overrides."""
    path = config_path or default_releases_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    active_env = os.environ if env is None else env
    auto_dev = bool(data.get("auto_deploy_dev", False))
    auto_prod = bool(data.get("auto_deploy_prod", False))
    bypass_risk = bool(data.get("bypass_risk_gates", False))
    auto_remediate = bool(data.get("auto_remediate_failures", False))
    try:
        approval_reminder = max(
            0.0,
            float(data.get("approval_reminder_seconds", DEFAULT_APPROVAL_REMINDER_SECONDS)),
        )
    except (TypeError, ValueError):
        approval_reminder = DEFAULT_APPROVAL_REMINDER_SECONDS
    auto_open_dep = bool(data.get("auto_open_deployments", True))

    env_dev = _parse_env_bool(active_env.get("FACTORY_AUTO_DEPLOY_DEV"))
    if env_dev is not None:
        auto_dev = env_dev
    env_prod = _parse_env_bool(active_env.get("FACTORY_AUTO_DEPLOY_PROD"))
    if env_prod is not None:
        auto_prod = env_prod
    env_bypass = _parse_env_bool(active_env.get("FACTORY_AUTO_DEPLOY_BYPASS_RISK"))
    if env_bypass is not None:
        bypass_risk = env_bypass
    env_remediate = _parse_env_bool(active_env.get("FACTORY_AUTO_REMEDIATE_FAILURES"))
    if env_remediate is not None:
        auto_remediate = env_remediate
    raw_reminder = active_env.get("FACTORY_APPROVAL_REMINDER_SECONDS")
    if raw_reminder is not None:
        try:
            approval_reminder = max(0.0, float(raw_reminder))
        except (TypeError, ValueError):
            pass
    env_auto_open = _parse_env_bool(active_env.get("FACTORY_AUTO_OPEN_DEPLOYMENTS"))
    if env_auto_open is not None:
        auto_open_dep = env_auto_open

    return ReleasesConfig(
        auto_deploy_dev=auto_dev,
        auto_deploy_prod=auto_prod,
        bypass_risk_gates=bypass_risk,
        auto_remediate_failures=auto_remediate,
        approval_reminder_seconds=approval_reminder,
        auto_open_deployments=auto_open_dep,
    )


def save_releases_config(cfg: ReleasesConfig, config_path: Path | None = None) -> Path:
    """Atomically persist `releases.json`."""
    path = config_path or default_releases_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def classify_stage_environment(stage: Mapping[str, Any]) -> str:
    """Classify a deploy stage as `'dev'` or `'prod'` (fail-safe default `'prod'`)."""
    raw_env = str(stage.get("env") or stage.get("environment") or "").strip().lower()
    if raw_env in _DEV_STAGE_TOKENS:
        return "dev"
    if raw_env in _PROD_STAGE_TOKENS:
        return "prod"
    for field_name in ("overlay", "name", "kustomization", "namespace"):
        val = str(stage.get(field_name) or "").strip().lower()
        if not val:
            continue
        tokens = [tok for tok in re.split(r"[/\-_.\s]+", val) if tok]
        if any(tok in _DEV_STAGE_TOKENS for tok in tokens):
            return "dev"
    return "prod"


def should_auto_deploy_stage(
    rel: ReleaseRecord,
    stage: Mapping[str, Any],
    cfg: ReleasesConfig,
) -> tuple[bool, str]:
    """Return `(eligible, reason)` for Factory-triggered auto-deploy of a manual stage."""
    env_kind = classify_stage_environment(stage)
    if env_kind == "dev" and not cfg.auto_deploy_dev:
        return (False, "auto_deploy_dev_disabled")
    if env_kind == "prod" and not cfg.auto_deploy_prod:
        return (False, "auto_deploy_prod_disabled")
    if not cfg.bypass_risk_gates:
        if bool(stage.get("hold")):
            return (False, "stage_on_hold")
        high_risk = sorted(
            {
                str(flag).strip().lower()
                for flag in (rel.risk_flags or ())
                if str(flag).strip().lower() in HIGH_RISK_DEPLOY_FLAGS
            }
        )
        if high_risk:
            return (False, f"high_risk_flags:{','.join(high_risk)}")
    return (True, f"auto_deploy_{env_kind}")
DEFAULT_RELEASE_POLL_INTERVAL = 30.0
DEFAULT_POST_MERGE_CI_SUPERSEDE_GRACE = 120.0  # 2m before checking git fetch for superseded SHAs
DEFAULT_POST_MERGE_CI_NO_STATUS_TIMEOUT = 1800.0  # 30m with zero Forgejo commit statuses
DEFAULT_POST_MERGE_CI_TIMEOUT = 7200.0  # 2h waiting on pending CI or missing release tag
DEFAULT_AUTODEPLOY_TIMEOUT = 2100.0  # 35m (matches auto-deploy.md 30m alert + grace)
DEFAULT_AUTODEPLOY_PR_REARM_AFTER = 300.0  # 5m before re-arming green unmerged auto-deploy PRs
MAX_AUTODEPLOY_PR_UPDATES = 3
DEFAULT_DEPLOYING_TIMEOUT = 1800.0  # 30m cap on a running bump-image.sh subprocess
DEFAULT_DEPLOYING_QUEUE_TIMEOUT = 2400.0  # 40m cap waiting behind another running deploy
DEFAULT_ROLLOUT_TIMEOUT = 900.0  # 15m
DEFAULT_KUBECTL_TIMEOUT = "10s"
DEFAULT_REMOTE_EXEC_ENV = "FACTORY_REMOTE_EXEC"
DEFAULT_NO_SYSTEMD_RUN_ENV = "FACTORY_NO_SYSTEMD_RUN"
QUEUED_DETAIL_PREFIX = "Queued bump-image.sh for "

_SEMVER_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
_PR_LINE_RE = re.compile(r"PR\s+#(\d+):\s*(https?://\S+)")
_MERGED_SHA_RE = re.compile(r"merged as\s+([0-9a-f]{7,40})\s+on\s+\S+", re.IGNORECASE)
_SHIP_WORKTREE_RE = re.compile(r"cd\s+(/[^\s&;]+/\.claude/worktrees/bump-[^\s&;]+)\s+&&\s+bash\s+scripts/ship\.sh")
_BUMP_BRANCH_RE = re.compile(r"(?:refs/heads/)?(feature/bump-[A-Za-z0-9._-]+)")
MAX_DEPLOY_AUTO_RETRIES = 2
DEPLOY_AUTO_RETRY_COOLDOWN_S = 45.0
DEPLOY_FAILED_ESCALATED_PREFIX = "deploy_failed_escalated:"
_NON_RETRYABLE_DEPLOY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("[fail] gitleaks", "security_gitleaks"),
    ("gitleaks failed", "security_gitleaks"),
    ("[fail] semgrep", "security_semgrep"),
    ("semgrep failed", "security_semgrep"),
    ("[fail] trivy", "security_trivy"),
    ("trivy-fs — found", "security_trivy"),
    ("[fail] yamllint", "lint_yamllint"),
    ("[fail] kubeconform", "lint_kubeconform"),
    ("[fail] shellcheck", "lint_shellcheck"),
    ("manifest unknown", "image_missing"),
    ("not found in harbor", "image_missing"),
)
_LEAKS_FOUND_RE = re.compile(r"(?<!no )\bleaks found\b", re.IGNORECASE)
_TRANSIENT_DEPLOY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("rerun ship.sh, it resumes", "ship_resumable"),
    ("could not open a pr", "forgejo_pr_open_lag"),
    ("opening the pr failed", "forgejo_pr_open_lag"),
    ("the target couldn't be found", "forgejo_branch_index_lag"),
    ("http 404", "forgejo_http_404"),
    ("http 500", "forgejo_http_5xx"),
    ("http 502", "forgejo_http_5xx"),
    ("http 503", "forgejo_http_5xx"),
    ("http 504", "forgejo_http_5xx"),
    ("connection reset", "connection_reset"),
    ("gnutls_handshake", "tls_handshake_flake"),
    ("cannot lock ref", "git_ref_lock_race"),
    ("unable to create", "git_lock_race"),
    ("could not read from remote", "git_remote_flake"),
    ("timed out", "timeout"),
    ("temporary failure", "temporary_failure"),
    ("terminated before writing exit status", "process_terminated"),
)


RELEASE_FAILED_STATUSES: frozenset[str] = frozenset({"ci_failed", "deploy_failed", "rollout_failed"})
RELEASE_SETTLED_STATUSES: frozenset[str] = frozenset({"deployed", "skipped"})


def is_release_ci_only(rel: Any) -> bool:
    """True when a release finished post-merge CI but has no deploy target (terminal `ci_green` with no stages)."""
    if isinstance(rel, Mapping):
        status, stages = rel.get("status"), rel.get("stages")
    else:
        status, stages = getattr(rel, "status", None), getattr(rel, "stages", None)
    return str(status or "") == "ci_green" and not stages


def is_release_settled(rel: Any) -> bool:
    """True when a release needs no further pipeline work: deployed, skipped, or CI-only with no deploy target."""
    status = str((rel.get("status") if isinstance(rel, Mapping) else getattr(rel, "status", "")) or "")
    return status in RELEASE_SETTLED_STATUSES or is_release_ci_only(rel)


_ROLLOUT_KUBE_TOKENS: tuple[str, ...] = (
    "validationfailed",
    "buildfailed",
    "artifactfailed",
    "reconciliationfailed",
    "createcontainerconfigerror",
    "invalidimagename",
    "kustomization",
    "helmrelease",
    "ingress",
    "configmap",
    "secret",
    "kubeconform",
    "yamllint",
)
_DEPLOY_APP_TOKENS: tuple[str, ...] = (
    "manifest unknown",
    "not found in harbor",
    "image_missing",
    "errimagepull",
    "imagepullbackoff",
)


def is_release_needs_operator_decision(rel: ReleaseRecord) -> bool:
    if rel.status == "await_deploy_approval":
        return True
    if rel.status == "deploy_failed" and (rel.last_notified_key or "").startswith(DEPLOY_FAILED_ESCALATED_PREFIX):
        return True
    return False


def read_deploy_log_tail(
    log_path: str | Path | None,
    *,
    max_lines: int = 35,
    max_chars: int = 3500,
) -> str:
    """Return a bounded sanitized tail of a release's deploy log if present on disk."""
    if not log_path:
        return ""
    path = Path(str(log_path)).expanduser()
    if not path.is_file():
        return ""
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = "\n".join(raw_lines[-max(1, int(max_lines)):]).strip()
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def release_remediation_scope_key(rel: ReleaseRecord) -> str:
    """Stable per-(release, stage, failure_status) key for remediation dedupe."""
    rid = (rel.release_id or "").strip()
    if ":" in rid:
        rid = rid.split(":", 1)[1]
    return f"{rid}:stage{int(rel.current_stage_idx)}:{(rel.status or '').strip()}"


def release_remediation_fingerprint(rel: ReleaseRecord) -> str:
    """Deterministic fingerprint incorporating release stage, failure status, and error digest."""
    scope = release_remediation_scope_key(rel)
    err = (rel.error_summary or rel.rollout_detail or "").strip()
    digest = hashlib.sha256(err.encode("utf-8", errors="replace")).hexdigest()[:10] if err else "none"
    return f"{scope}:{digest}"


def is_release_approval_stalled(
    rel: ReleaseRecord,
    *,
    now: float | None = None,
    reminder_seconds: float = DEFAULT_APPROVAL_REMINDER_SECONDS,
    stage_entered_at: float | None = None,
) -> tuple[bool, float]:
    """Return `(stalled, wait_seconds)` for releases waiting in `await_deploy_approval`."""
    if rel.status != "await_deploy_approval":
        return (False, 0.0)
    ref_now = time.time() if now is None else float(now)
    anchor = (
        float(stage_entered_at)
        if stage_entered_at is not None
        else float(rel.updated_at or rel.created_at or ref_now)
    )
    wait_seconds = max(0.0, ref_now - anchor)
    if (rel.last_notified_key or "").startswith(APPROVAL_STALL_NOTIFY_PREFIX):
        return (True, wait_seconds)
    threshold = max(0.0, float(reminder_seconds))
    if threshold <= 0.0:
        return (False, 0.0)
    return (wait_seconds >= threshold, wait_seconds)


def is_release_auto_remediable(rel: ReleaseRecord) -> tuple[bool, str]:
    """Return `(eligible, reason)` for autonomous persistent-fix spawning."""
    status = (rel.status or "").strip()
    if status not in RELEASE_FAILED_STATUSES:
        return (False, "not_failed")
    if status == "deploy_failed" and not (rel.last_notified_key or "").startswith(DEPLOY_FAILED_ESCALATED_PREFIX):
        return (False, "awaiting_transient_retry")
    return (True, status)


def classify_remediation_target(
    rel: ReleaseRecord,
    *,
    kube_repo: Path,
    log_tail: str = "",
    target_mode: str = "auto",
) -> tuple[str, Path, str]:
    """Choose whether a persistent fix belongs in the app repo or kube-lvl47."""
    raw_mode = (target_mode or "auto").strip()
    mode_l = raw_mode.lower()
    raw_app = (rel.repo_root or "").strip()
    if ":" in raw_app and not raw_app.startswith("/") and not raw_app.startswith("~"):
        raw_app = raw_app.split(":", 1)[1]
    app_path = Path(raw_app).expanduser() if raw_app else None
    kube_path = Path(kube_repo).expanduser()

    if mode_l == "app":
        if app_path is not None and str(app_path):
            return ("app", app_path, "operator_selected_app_repo")
        return ("kube", kube_path, "app_repo_missing_fallback_kube")
    if mode_l in ("kube", "kube-lvl47", "gitops"):
        return ("kube", kube_path, "operator_selected_kube_repo")
    if mode_l != "auto":
        return ("custom", Path(raw_mode).expanduser(), "operator_selected_path")

    status = (rel.status or "").strip()
    combined = f"{rel.error_summary or ''}\n{rel.rollout_detail or ''}\n{log_tail or ''}".lower()

    if status == "ci_failed":
        if app_path is not None and str(app_path):
            return ("app", app_path, "post_merge_ci_failed_in_app_repo")
        return ("kube", kube_path, "ci_failed_without_app_path")

    if status == "deploy_failed":
        if any(tok in combined for tok in _DEPLOY_APP_TOKENS) and app_path is not None and str(app_path):
            return ("app", app_path, "missing_container_image_in_app_repo")
        if kube_path.is_dir() or app_path is None:
            return ("kube", kube_path, "deploy_script_or_gitops_manifest_failure")
        return ("app", app_path, "deploy_failed_kube_repo_unavailable")

    if status == "rollout_failed":
        if any(tok in combined for tok in _ROLLOUT_KUBE_TOKENS):
            return ("kube", kube_path, "flux_or_kustomize_manifest_failure")
        if app_path is not None and str(app_path) and app_path.is_dir():
            return ("app", app_path, "workload_runtime_failure_in_app_repo")
        return ("kube", kube_path, "rollout_failed_default_gitops_repo")

    if app_path is not None and str(app_path):
        return ("app", app_path, "default_app_repo")
    return ("kube", kube_path, "default_kube_repo")


def build_release_remediation_bead(
    rel: ReleaseRecord,
    *,
    target_kind: str,
    target_repo: Path,
    kube_repo: Path,
    rationale: str,
    log_tail: str = "",
    operator_note: str = "",
    auto: bool = False,
) -> dict[str, Any]:
    """Build a self-contained diagnostic bead spec instructing a factory lane to deliver a persistent fix."""
    raw_rid = (rel.release_id or "").strip()
    if ":" in raw_rid:
        raw_rid = raw_rid.split(":", 1)[1]
    stage = rel.current_stage or {}
    stage_name = str(stage.get("name") or stage.get("overlay") or "release").strip()
    tag_or_sha = (rel.tag or (rel.commit_sha or "")[:10] or raw_rid).strip()
    status = (rel.status or "failed").strip()
    title = f"[deploy-fix] {rel.repo_name} {tag_or_sha} {status} ({stage_name})"
    labels = [
        "factory-auto",
        "deploy-fix",
        f"release:{raw_rid}",
        f"failure:{status}",
    ]
    if rel.commit_sha and len(rel.commit_sha) >= 7:
        labels.append(f"sha:{rel.commit_sha[:8]}")

    cluster = str(stage.get("cluster") or "").strip()
    namespace = str(stage.get("namespace") or "").strip()
    kustomization = str(stage.get("kustomization") or "").strip()
    overlay = str(stage.get("overlay") or "").strip()
    images = [str(im) for im in (stage.get("images") or []) if str(im).strip()]

    lines: list[str] = [
        f"Deployment remediation spawned {'automatically by Factory Deployments' if auto else 'by operator from Factory Deployments'}.",
        "",
        "## Release Context",
        f"- Release ID: `{rel.release_id}`",
        f"- App repo: `{rel.repo_name}` (`{rel.repo_root or 'unknown'}`)",
        f"- GitOps repo: `{kube_repo}`",
        f"- Remediation target repo: `{target_repo}` (`{target_kind}` — {rationale})",
        f"- Branch / Commit / Tag: `{rel.base_branch}` @ `{rel.commit_sha[:12]}` (tag: `{rel.tag or 'none'}`)",
        f"- Status / CI: `{status}` / `{rel.ci_state}`",
        f"- Stage ({rel.current_stage_idx + 1}/{max(1, len(rel.stages))}): `{stage_name}`",
    ]
    if cluster or namespace or kustomization or overlay:
        lines.append(
            f"- Target cluster/ns/kustomization/overlay: cluster=`{cluster or '-'}` ns=`{namespace or '-'}` "
            f"ks=`{kustomization or '-'}` overlay=`{overlay or '-'}`"
        )
    if images:
        lines.append(f"- Images: `{', '.join(images)}`")
    if rel.pr_url:
        lines.append(f"- App PR: {rel.pr_url}")
    if rel.kube_pr_url:
        lines.append(f"- Kube PR: {rel.kube_pr_url}")
    if rel.risk_flags:
        lines.append(f"- Risk flags: {', '.join(rel.risk_flags)}")
    if rel.failed_checks:
        lines.append(f"- Failed CI checks: {', '.join(rel.failed_checks)}")
    if rel.error_summary:
        lines.append(f"- Error summary: {rel.error_summary}")
    if rel.rollout_detail:
        lines.append(f"- Rollout detail: {rel.rollout_detail}")
    if rel.rollback_cmd:
        lines.append(f"- Emergency rollback command (reference only): `{rel.rollback_cmd}`")
    if operator_note.strip():
        lines.extend(["", "## Operator Hint", operator_note.strip()])

    diag_cmds: list[str] = []
    if status == "ci_failed" and rel.repo_slug and rel.commit_sha:
        diag_cmds.append(f"factory-ctl ci-logs --repo {rel.repo_slug} --sha {rel.commit_sha} --json")
    if cluster and namespace:
        diag_cmds.append(f"kubectl --context {cluster} -n {namespace} get pods,events --sort-by=.lastTimestamp")
    if cluster and kustomization:
        diag_cmds.append(f"kubectl --context {cluster} -n flux-system get kustomization {kustomization} -o yaml")
    if rel.deploy_log_path:
        diag_cmds.append(f"tail -n 120 {shlex.quote(rel.deploy_log_path)}")
    if diag_cmds:
        lines.extend(["", "## First Diagnostic Commands"])
        for cmd in diag_cmds:
            lines.append(f"- `{cmd}`")

    if log_tail.strip():
        lines.extend(["", "## Deploy Log Tail", "```text", log_tail.strip(), "```"])

    lines.extend(
        [
            "",
            "## Autonomous Persistent-Fix Mandate",
            "1. Examine the exact root cause first using the failure logs, CI logs, or cluster/Flux status above.",
            "2. Implement a **persistent Git-backed fix** in source/GitOps code so the fix survives reconciles and future deploys — NEVER leave ad-hoc `kubectl edit`/`kubectl patch` cluster drift.",
            "3. Fix autonomously **without blocking on the user** whenever the cause is deterministic and safe within repo policy (code bug, CI regression, kustomize/manifest/lint/probe/resource/config/script fix).",
            "4. Escalate to the user (`NEEDS_USER`) ONLY if blocked by missing credentials/secrets, destructive database/data operations, or an ambiguous product decision.",
            "5. Run local verification tests/linters before committing and delivering through the repository's normal PR/merge workflow.",
            f"6. After the fix lands, verify whether `factory-ctl release recheck {raw_rid} --tick` or the new merged release rolls out cleanly.",
        ]
    )

    return {
        "title": title,
        "description": "\n".join(lines),
        "priority": 1,
        "labels": labels,
        "target_kind": target_kind,
        "target_repo": str(target_repo),
        "rationale": rationale,
        "scope_key": release_remediation_scope_key(rel),
        "fingerprint": release_remediation_fingerprint(rel),
    }


def classify_deploy_failure_transient(error_summary: str | None, log_tail: str = "") -> tuple[bool, str]:
    combined = f"{error_summary or ''}\n{log_tail or ''}".lower()
    if not combined.strip():
        return (False, "unknown_failure")
    if _LEAKS_FOUND_RE.search(combined):
        return (False, "security_gitleaks")
    for needle, reason in _NON_RETRYABLE_DEPLOY_PATTERNS:
        if needle in combined:
            return (False, reason)
    if "non-fast-forward push blocked" in combined:
        if _BUMP_BRANCH_RE.search(f"{error_summary or ''}\n{log_tail or ''}"):
            return (True, "stale_bump_branch_non_ff")
        return (False, "non_fast_forward")
    for needle, reason in _TRANSIENT_DEPLOY_PATTERNS:
        if needle in combined:
            return (True, reason)
    return (False, "non_transient_failure")


def extract_bump_branch_name(error_summary: str | None, log_tail: str = "", *, worktree: Path | None = None) -> str:
    combined = f"{error_summary or ''}\n{log_tail or ''}"
    match = _BUMP_BRANCH_RE.search(combined)
    if match:
        return match.group(1)
    if worktree is not None and worktree.name.startswith("bump-"):
        return f"feature/{worktree.name}"
    return ""


def extract_resumable_ship_worktree(
    error_summary: str | None,
    log_tail: str = "",
    *,
    kube_repo: Path | None = None,
) -> Path | None:
    combined = f"{error_summary or ''}\n{log_tail or ''}"
    match = _SHIP_WORKTREE_RE.search(combined)
    if not match:
        return None
    wt = Path(match.group(1)).resolve()
    if kube_repo is not None:
        expected_parent = (kube_repo.resolve() / ".claude" / "worktrees").resolve()
        try:
            wt.relative_to(expected_parent)
        except ValueError:
            return None
    if not wt.is_dir() or not (wt / "scripts" / "ship.sh").is_file():
        return None
    return wt
_BAD_POD_WAITING_REASONS = frozenset(
    {
        "CrashLoopBackOff",
        "ImagePullBackOff",
        "ErrImagePull",
        "CreateContainerConfigError",
        "InvalidImageName",
    }
)
_FLUX_FATAL_REASONS = frozenset(
    {
        "HealthCheckFailed",
        "BuildFailed",
        "ValidationFailed",
        "ArtifactFailed",
        "ReconciliationFailed",
    }
)


@dataclass(frozen=True)
class RolloutCheckResult:
    state: str  # "ready" | "pending" | "failed"
    detail: str


@dataclass(frozen=True)
class ResolvedDeployTarget:
    repo_name: str
    kube_repo: Path
    tag_strategy: str  # "release_tag" | "describe" | "commit_sha" | "none"
    stages: list[dict[str, Any]] = field(default_factory=list)
    deploy_mode: str = "none"  # "auto_watch" | "manual" | "none"
    trigger_paths: tuple[str, ...] = ()


def _run_cmd(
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


def _git(repo_dir: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    git_env = dict(os.environ)
    git_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return _run_cmd(["git", "-C", str(repo_dir), *args], timeout=timeout, env=git_env)


def _git_fetch(
    repo_dir: Path,
    *args: str,
    timeout: float = DEFAULT_GIT_FETCH_TIMEOUT_S,
    attempts: int = DEFAULT_GIT_RETRY_ATTEMPTS,
    backoff_s: float = DEFAULT_GIT_RETRY_BACKOFF_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    return run_git_with_transient_retry(
        lambda: _git(repo_dir, "fetch", *args, timeout=timeout),
        attempts=attempts,
        backoff_s=backoff_s,
        sleep_fn=sleep_fn,
    )


def _strip_yaml_scalar(value: str) -> str:
    val = value.split("#", 1)[0].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_auto_deploy_yaml(path: Path) -> list[dict[str, Any]]:
    """Parse kube-lvl47 deploy/auto-deploy.yaml apps list using stdlib only."""
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    entries: list[dict[str, Any]] = []
    in_apps = False
    cur: dict[str, Any] | None = None

    for raw in lines:
        cleaned = raw.split("#", 1)[0].rstrip()
        if not cleaned.strip():
            continue
        stripped = cleaned.strip()
        if not in_apps:
            if stripped == "apps:":
                in_apps = True
            continue
        if not raw.startswith(" ") and not raw.startswith("\t"):
            break
        if stripped.startswith("- "):
            if cur:
                entries.append(cur)
            cur = {}
            rest = stripped[2:].strip()
            if ":" in rest:
                k, _, v = rest.partition(":")
                cur[k.strip()] = _parse_auto_val(k.strip(), v)
        elif cur is not None and ":" in stripped:
            k, _, v = stripped.partition(":")
            cur[k.strip()] = _parse_auto_val(k.strip(), v)
    if cur:
        entries.append(cur)
    return entries


def _parse_auto_val(key: str, raw_val: str) -> Any:
    val = _strip_yaml_scalar(raw_val)
    if key == "hold":
        return val.lower() in ("true", "yes", "1")
    return val


def _image_short_name(image_ref: str) -> str:
    return image_ref.strip().rstrip("/").rsplit("/", 1)[-1]


def _repo_name_match_keys(repo_name: str) -> list[str]:
    """Return normalized lookup keys for matching repo names to deploy targets / images."""
    raw = (repo_name or "").strip().lower()
    if not raw:
        return []
    keys: list[str] = [raw]
    dashed = raw.replace(".", "-")
    if dashed not in keys:
        keys.append(dashed)
    if "." in raw:
        stem = raw.rsplit(".", 1)[0]
        if stem and stem not in keys:
            keys.append(stem)
        stem_dashed = stem.replace(".", "-")
        if stem_dashed and stem_dashed not in keys:
            keys.append(stem_dashed)
    return keys


def stage_image_tag(rel: ReleaseRecord, stage: Mapping[str, Any] | None = None) -> str:
    """Resolve the image tag to bump/watch for a specific stage, respecting per-stage `tag_prefix`."""
    raw_tag = str(rel.tag or "").strip()
    if not raw_tag:
        return ""
    cur_stage = stage if stage is not None else rel.current_stage
    if not isinstance(cur_stage, Mapping):
        return raw_tag
    stage_prefix = str(cur_stage.get("tag_prefix") or "")
    first_prefix = str((rel.stages[0].get("tag_prefix") if rel.stages else "") or "")
    base_tag = raw_tag
    if first_prefix and base_tag.startswith(first_prefix):
        base_tag = base_tag[len(first_prefix) :]
    if stage_prefix:
        return raw_tag if raw_tag.startswith(stage_prefix) else f"{stage_prefix}{base_tag}"
    return base_tag


def _normalize_stage(raw_stage: Mapping[str, Any], *, auto_deploy: bool = False) -> dict[str, Any]:
    images = [str(x).strip() for x in (raw_stage.get("images") or []) if str(x).strip()]
    also_verify = [
        dict(v)
        for v in (raw_stage.get("also_verify") or [])
        if isinstance(v, Mapping) and v.get("cluster") and v.get("kustomization")
    ]
    return {
        "name": str(raw_stage.get("name") or raw_stage.get("overlay") or "prod"),
        "overlay": str(raw_stage.get("overlay") or ""),
        "cluster": str(raw_stage.get("cluster") or "bay"),
        "kustomization": str(raw_stage.get("kustomization") or ""),
        "namespace": str(raw_stage.get("namespace") or raw_stage.get("kustomization") or ""),
        "images": images,
        "also_verify": also_verify,
        "env": classify_stage_environment(raw_stage),
        "auto_deploy": bool(raw_stage.get("auto_deploy", auto_deploy)),
        "hold": bool(raw_stage.get("hold", False)),
        "track": str(raw_stage.get("track") or ""),
        "tag_prefix": str(raw_stage.get("tag_prefix") or ""),
    }


def load_deploy_targets_config(
    config_path: Path | None = None,
    *,
    kube_repo_override: Path | None = None,
) -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
    """Return (kube_repo_path, targets_by_repo, auto_deploy_entries)."""
    cfg_file = config_path or DEFAULT_DEPLOY_TARGETS_PATH
    cfg: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = {}

    kube_repo = (
        kube_repo_override
        or Path(str(cfg.get("kube_repo") or DEFAULT_KUBE_REPO)).expanduser()
    ).resolve()
    targets: dict[str, Any] = dict(cfg.get("targets") or {})

    # Optional override hosted directly in kube-lvl47 if added later.
    override_json = kube_repo / "deploy/release-targets.json"
    if override_json.is_file():
        try:
            ov = json.loads(override_json.read_text(encoding="utf-8"))
            if isinstance(ov, dict) and isinstance(ov.get("targets"), dict):
                targets.update(ov["targets"])
        except (OSError, ValueError):
            pass

    auto_file = kube_repo / str(cfg.get("auto_deploy_file") or "deploy/auto-deploy.yaml")
    auto_entries = parse_auto_deploy_yaml(auto_file)
    return kube_repo, targets, auto_entries


def resolve_deploy_target(
    repo_name: str,
    *,
    config_path: Path | None = None,
    kube_repo_override: Path | None = None,
) -> ResolvedDeployTarget:
    """Resolve kube-lvl47 deploy stages and mode for a repository name."""
    kube_repo, targets, auto_entries = load_deploy_targets_config(
        config_path=config_path,
        kube_repo_override=kube_repo_override,
    )
    match_keys = _repo_name_match_keys(repo_name)
    raw_target = None
    for candidate_key in match_keys:
        for tname, tcfg in targets.items():
            if tname.strip().lower() == candidate_key and isinstance(tcfg, Mapping):
                raw_target = tcfg
                break
        if raw_target is not None:
            break

    auto_by_overlay_img: dict[tuple[str, str], dict[str, Any]] = {}
    auto_by_short: dict[str, list[dict[str, Any]]] = {}
    for entry in auto_entries:
        img = str(entry.get("image") or "")
        short = _image_short_name(img).lower()
        overlay = str(entry.get("overlay") or "")
        if short and overlay:
            auto_by_overlay_img[(overlay, short)] = entry
            auto_by_short.setdefault(short, []).append(entry)

    stages: list[dict[str, Any]] = []
    tag_strategy = "none"
    trigger_paths: tuple[str, ...] = ()

    if raw_target is not None:
        tag_strategy = str(raw_target.get("tag_strategy") or "release_tag")
        raw_triggers = raw_target.get("trigger_paths") or []
        if isinstance(raw_triggers, (list, tuple)):
            trigger_paths = tuple(str(p).strip() for p in raw_triggers if str(p).strip())
        for st in raw_target.get("stages") or []:
            if not isinstance(st, Mapping):
                continue
            norm = _normalize_stage(st)
            imgs_lower = [i.lower() for i in norm["images"]]
            matched_auto = [
                auto_by_overlay_img[(norm["overlay"], im)]
                for im in imgs_lower
                if (norm["overlay"], im) in auto_by_overlay_img
            ]
            if matched_auto and len(matched_auto) == len(imgs_lower):
                all_active = all(not bool(e.get("hold")) for e in matched_auto)
                norm["auto_deploy"] = all_active
                norm["hold"] = any(bool(e.get("hold")) for e in matched_auto)
                if matched_auto[0].get("track"):
                    norm["track"] = str(matched_auto[0]["track"])
                if matched_auto[0].get("tag_prefix"):
                    norm["tag_prefix"] = str(matched_auto[0]["tag_prefix"])
            stages.append(norm)
    else:
        matched_entries: list[dict[str, Any]] = []
        for candidate_key in match_keys:
            matched_entries = list(auto_by_short.get(candidate_key) or [])
            if matched_entries:
                break
        if not matched_entries:
            for candidate_key in match_keys:
                for short, items in auto_by_short.items():
                    if short == f"{candidate_key}-frontend" or short == f"{candidate_key}-relay":
                        matched_entries.extend(items)
                if matched_entries:
                    break
        if matched_entries:
            track = str(matched_entries[0].get("track") or "release")
            tag_strategy = "describe" if track == "describe" else "release_tag"
            for entry in matched_entries:
                short = _image_short_name(str(entry.get("image") or ""))
                hold = bool(entry.get("hold"))
                stages.append(
                    _normalize_stage(
                        {
                            "name": f"{entry.get('kustomization') or entry.get('overlay')}-{entry.get('cluster') or 'bay'}",
                            "overlay": entry.get("overlay"),
                            "cluster": entry.get("cluster") or "bay",
                            "kustomization": entry.get("kustomization"),
                            "namespace": entry.get("namespace") or entry.get("kustomization"),
                            "images": [short],
                            "auto_deploy": not hold,
                            "hold": hold,
                            "track": entry.get("track") or "release",
                            "tag_prefix": entry.get("tag_prefix") or "",
                        }
                    )
                )

    if not stages:
        return ResolvedDeployTarget(
            repo_name=repo_name,
            kube_repo=kube_repo,
            tag_strategy="none",
            stages=[],
            deploy_mode="none",
        )

    deploy_mode = "auto_watch" if stages[0].get("auto_deploy") else "manual"
    return ResolvedDeployTarget(
        repo_name=repo_name,
        kube_repo=kube_repo,
        tag_strategy=tag_strategy,
        stages=stages,
        deploy_mode=deploy_mode,
        trigger_paths=trigger_paths,
    )


def commit_matches_trigger_paths(
    repo_root: Path,
    commit_sha: str,
    trigger_paths: Sequence[str],
    *,
    base_branch: str | None = None,
) -> bool:
    patterns = [str(p).strip().lstrip("/") for p in (trigger_paths or ()) if str(p).strip()]
    if not patterns:
        return True
    if not repo_root.is_dir() or not commit_sha:
        return True
    proc = _git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "--first-parent", commit_sha)
    if proc.returncode != 0:
        # Server-side squash merges may not be fetched locally yet; fetch once before failing open.
        fetch_ref = (base_branch or "").strip() or commit_sha
        fetched = _git_fetch(repo_root, "--quiet", "origin", fetch_ref, timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
        if fetched.returncode != 0 and base_branch:
            _git_fetch(repo_root, "--quiet", "origin", timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
        proc = _git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "--first-parent", commit_sha)
        if proc.returncode != 0:
            return True
    changed = [ln.strip().lstrip("/") for ln in proc.stdout.splitlines() if ln.strip()]
    if not changed:
        return False
    for path in changed:
        for pat in patterns:
            norm = pat[:-2] if pat.endswith("/**") else pat
            if norm.endswith("/"):
                if path.startswith(norm):
                    return True
            elif path == norm or path.startswith(norm + "/"):
                return True
    return False


def detect_risk_flags(repo_root: Path, commit_sha: str) -> list[str]:
    """Scan a merged commit's changed paths for deploy-sensitive risk signals."""
    if not repo_root.is_dir() or not commit_sha:
        return []
    proc = _git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha)
    if proc.returncode != 0:
        return []
    paths = [ln.strip().lower() for ln in proc.stdout.splitlines() if ln.strip()]
    flags: list[str] = []
    if any(
        "alembic/versions/" in p or "/migrations/" in p or p.startswith("migrations/") or p.endswith(".sql")
        for p in paths
    ):
        flags.append("db-migration")
    if any("n8n/workflows/" in p for p in paths):
        flags.append("n8n-workflow")
    if any(
        p.endswith(".env.example")
        or p.endswith("docker-compose.yml")
        or p.endswith("docker-compose.yaml")
        or "secrets" in p
        or p.endswith("/config.py")
        or p.endswith("/settings.py")
        for p in paths
    ):
        flags.append("env-or-config")
    if any(
        Path(p).name in ("dockerfile", "pyproject.toml", "uv.lock", "package.json", "package-lock.json")
        or Path(p).name.startswith("dockerfile.")
        for p in paths
    ):
        flags.append("image-deps")
    return flags


def read_overlay_pins(kube_repo: Path, overlay: str, images: list[str]) -> dict[str, str]:
    """Read currently pinned newTag values for images in a kube-lvl47 overlay."""
    rel = f"{overlay.strip('/')}/kustomization.yaml"
    text = ""
    show_proc = _git(kube_repo, "show", f"origin/master:{rel}")
    if show_proc.returncode == 0 and show_proc.stdout:
        text = show_proc.stdout
    else:
        fpath = kube_repo / rel
        if fpath.is_file():
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
    if not text:
        return {}

    wanted = {im.strip().lower(): im.strip() for im in images if im.strip()}
    pins: dict[str, str] = {}
    in_images = False
    cur_names: set[str] = set()
    cur_tag: str | None = None

    def _flush() -> None:
        nonlocal cur_names, cur_tag
        if cur_tag:
            for nm in cur_names:
                if nm in wanted:
                    pins[wanted[nm]] = cur_tag
        cur_names = set()
        cur_tag = None

    for raw in text.splitlines():
        cleaned = raw.split("#", 1)[0].rstrip()
        if not cleaned.strip():
            continue
        stripped = cleaned.strip()
        if not in_images:
            if stripped == "images:":
                in_images = True
            continue
        if not raw.startswith(" ") and not raw.startswith("\t"):
            _flush()
            break
        if stripped.startswith("- "):
            _flush()
            rest = stripped[2:].strip()
            if ":" in rest:
                k, _, v = rest.partition(":")
                k = k.strip()
                val = _strip_yaml_scalar(v)
                if k in ("name", "newName") and val:
                    cur_names.add(val.lower())
                    cur_names.add(_image_short_name(val).lower())
                elif k == "newTag" and val:
                    cur_tag = val
        elif ":" in stripped:
            k, _, v = stripped.partition(":")
            k = k.strip()
            val = _strip_yaml_scalar(v)
            if k in ("name", "newName") and val:
                cur_names.add(val.lower())
                cur_names.add(_image_short_name(val).lower())
            elif k == "newTag" and val:
                cur_tag = val
    _flush()
    return pins


def build_rollback_command(
    kube_repo: Path,
    overlay: str,
    previous_pins: Mapping[str, str],
    *,
    repo_name: str,
    failed_tag: str | None = None,
) -> str | None:
    if not overlay or not previous_pins:
        return None
    pairs = " ".join(f"{shlex.quote(k)}={shlex.quote(v)}" for k, v in sorted(previous_pins.items()))
    note = f"rollback {repo_name}" + (f" from {failed_tag}" if failed_tag else "")
    script = kube_repo / "scripts/bump-image.sh"
    return (
        f"bash {shlex.quote(str(script))} --overlay {shlex.quote(overlay)} "
        f"{pairs} --note {shlex.quote(note)}"
    )


def evaluate_push_ci(combined: Mapping[str, Any]) -> tuple[str, dict[str, str], list[str]]:
    """Evaluate Forgejo combined commit statuses for post-merge push CI."""
    all_statuses: dict[str, str] = {}
    urls: dict[str, str] = {}
    for entry in combined.get("statuses") or []:
        if not isinstance(entry, Mapping):
            continue
        ctx = str(entry.get("context") or "").strip()
        if not ctx:
            continue
        all_statuses[ctx] = str(entry.get("status") or "").strip().lower()
        u = str(entry.get("target_url") or "").strip()
        if u:
            urls[ctx] = u

    combined_state = str(combined.get("state") or "").strip().lower()
    if not all_statuses:
        if combined_state in ("failure", "error"):
            return "failure", {}, ["combined_status"]
        return "pending", {}, []

    push_only = {k: v for k, v in all_statuses.items() if "(push)" in k.lower()}
    relevant = push_only if push_only else all_statuses
    failed = [k for k, v in relevant.items() if v in ("failure", "error")]
    pending = [k for k, v in relevant.items() if v not in ("success", "skipped", "failure", "error")]
    if failed or combined_state in ("failure", "error"):
        failed_fmt = [f"{c} ({urls[c]})" if c in urls else c for c in (failed or ["combined_status"])]
        return "failure", relevant, failed_fmt
    if pending or combined_state == "pending":
        return "pending", relevant, []
    return "success", relevant, []


def resolve_release_tag(
    repo_root: Path,
    commit_sha: str,
    *,
    strategy: str = "release_tag",
    tag_prefix: str = "",
    client: ForgejoClient | None = None,
    repo_slug: str | None = None,
) -> str | None:
    """Resolve the release/describe tag pointing at commit_sha."""
    if strategy == "none":
        return None
    if strategy == "commit_sha":
        sha = (commit_sha or "").strip()
        return f"{tag_prefix}{sha}" if sha else None

    tags_at_sha: list[str] = []
    if client is not None and repo_slug:
        try:
            data = client.request("GET", f"repos/{repo_slug}/tags?limit=30")
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, Mapping):
                        continue
                    commit = item.get("commit") if isinstance(item.get("commit"), Mapping) else {}
                    if str(commit.get("sha") or "") == commit_sha:
                        nm = str(item.get("name") or "").strip()
                        if nm:
                            tags_at_sha.append(nm)
        except Exception:
            pass

    if not tags_at_sha and repo_root.is_dir():
        _git_fetch(repo_root, "--tags", "--quiet", "origin", timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
        pt = _git(repo_root, "tag", "--points-at", commit_sha)
        if pt.returncode == 0:
            tags_at_sha = [ln.strip() for ln in pt.stdout.splitlines() if ln.strip()]

    semver_tags = [t for t in tags_at_sha if _SEMVER_TAG_RE.match(t)]
    if semver_tags:
        return f"{tag_prefix}{semver_tags[0]}"
    if tags_at_sha and strategy != "release_tag":
        return f"{tag_prefix}{tags_at_sha[0]}"

    if strategy == "describe" and repo_root.is_dir():
        desc = _git(repo_root, "describe", "--tags", "--long", commit_sha)
        if desc.returncode == 0 and desc.stdout.strip():
            val = desc.stdout.strip()
            if val.endswith("-0-g" + commit_sha[: len(val.rsplit("-g", 1)[-1])]):
                base_tag = val.rsplit("-0-g", 1)[0]
                return f"{tag_prefix}{base_tag}"
            return f"{tag_prefix}{val}"
        desc_always = _git(repo_root, "describe", "--tags", "--always", commit_sha)
        if desc_always.returncode == 0 and desc_always.stdout.strip():
            return f"{tag_prefix}{desc_always.stdout.strip()}"
    return None


def _is_commit_on_origin_branch(repo_dir: Path, base_branch: str, commit_sha: str) -> bool | None:
    """Return False only when origin/<base_branch> is freshly fetched and excludes commit_sha."""
    branch = (base_branch or "").strip()
    sha = (commit_sha or "").strip()
    if not branch or not sha or not repo_dir.is_dir():
        return None
    fetch = _git_fetch(repo_dir, "--quiet", "origin", branch, timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
    if fetch.returncode != 0:
        return None
    rev = _git(repo_dir, "rev-parse", "--verify", f"origin/{branch}")
    if rev.returncode != 0 or not rev.stdout.strip():
        return None
    anc = _git(repo_dir, "merge-base", "--is-ancestor", sha, f"origin/{branch}")
    return anc.returncode == 0


def _is_ancestor_in_repo(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant:
        return False
    if ancestor == descendant or descendant.startswith(ancestor) or ancestor.startswith(descendant):
        return True
    if not repo_dir.is_dir():
        return False
    if _git(repo_dir, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0:
        return True
    _git_fetch(repo_dir, "--quiet", "origin", "master", timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
    return _git(repo_dir, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _git_commit_exists(repo_dir: Path, commit_sha: str) -> bool:
    sha = (commit_sha or "").strip()
    if not sha or not repo_dir.is_dir():
        return False
    proc = _git(repo_dir, "cat-file", "-e", f"{sha}^{{commit}}")
    return proc.returncode == 0


def _parse_kustomization_image_tags(text: str) -> dict[str, str]:
    """Extract `{image_short_name: newTag}` from a kustomization.yaml `images:` section."""
    tags: dict[str, str] = {}
    in_images = False
    cur_name = ""
    cur_new_name = ""
    cur_tag = ""

    def _flush() -> None:
        if cur_tag:
            for ref in (cur_name, cur_new_name):
                short = _image_short_name(ref)
                if short:
                    tags[short] = cur_tag

    for raw in text.splitlines():
        cleaned = raw.split("#", 1)[0].rstrip()
        if not cleaned.strip():
            continue
        stripped = cleaned.strip()
        if not in_images:
            if stripped == "images:":
                in_images = True
            continue
        if not raw.startswith(" ") and not raw.startswith("\t"):
            break
        if stripped.startswith("- "):
            _flush()
            cur_name = ""
            cur_new_name = ""
            cur_tag = ""
            rest = stripped[2:].strip()
            if ":" in rest:
                k, _, v = rest.partition(":")
                key = k.strip()
                val = _strip_yaml_scalar(v)
                if key == "name":
                    cur_name = val
                elif key == "newName":
                    cur_new_name = val
                elif key == "newTag":
                    cur_tag = val
        elif ":" in stripped:
            k, _, v = stripped.partition(":")
            key = k.strip()
            val = _strip_yaml_scalar(v)
            if key == "name":
                cur_name = val
            elif key == "newName":
                cur_new_name = val
            elif key == "newTag":
                cur_tag = val
    _flush()
    return tags


def _read_overlay_kustomization(
    kube_repo: Path,
    overlay: str,
    *,
    fetch_origin: bool = True,
) -> tuple[str, str]:
    """Return `(kustomization_yaml_text, pin_commit_sha)` for `overlay`, preferring `origin/master`."""
    rel_file = f"{overlay.strip().strip('/')}/kustomization.yaml"
    if not overlay.strip() or not kube_repo.is_dir():
        return ("", "")
    if (kube_repo / ".git").exists():
        if fetch_origin:
            _git_fetch(kube_repo, "--quiet", "origin", "master", timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
        rev = _git(kube_repo, "rev-parse", "--verify", "origin/master")
        ref = "origin/master" if rev.returncode == 0 else "HEAD"
        show = _git(kube_repo, "show", f"{ref}:{rel_file}")
        if show.returncode == 0 and show.stdout:
            log = _git(kube_repo, "log", "-n", "1", "--format=%H", ref, "--", rel_file)
            pin_sha = log.stdout.strip().lower() if log.returncode == 0 else ""
            return (show.stdout, pin_sha)
    local_file = kube_repo / rel_file
    if local_file.is_file():
        try:
            return (local_file.read_text(encoding="utf-8", errors="replace"), "")
        except OSError:
            return ("", "")
    return ("", "")


_SEMVER_TAG_RE = re.compile(
    r"^(?P<prefix>[A-Za-z][A-Za-z0-9._-]*-)?v?(?P<maj>\d+)\.(?P<min>\d+)\.(?P<pat>\d+)(?:-(?P<dist>\d+)-g[0-9a-f]+)?$",
    re.IGNORECASE,
)


def _parse_release_tag_tuple(tag: str) -> tuple[str, int, int, int, int] | None:
    raw = (tag or "").strip()
    if not raw:
        return None
    m = _SEMVER_TAG_RE.match(raw)
    if not m:
        return None
    prefix = (m.group("prefix") or "").lower()
    return (
        prefix,
        int(m.group("maj")),
        int(m.group("min")),
        int(m.group("pat")),
        int(m.group("dist") or 0),
    )


def _overlay_pins_newer_than_tag(
    kustomization_text: str,
    images: Sequence[str],
    tag: str,
) -> str | None:
    """Return the newer pinned tag if every tracked image in the overlay is strictly newer than `tag`."""
    target_ver = _parse_release_tag_tuple(tag)
    cleaned_images = [_image_short_name(str(img)) for img in images if str(img or "").strip()]
    if not kustomization_text or target_ver is None or not cleaned_images:
        return None
    pins = _parse_kustomization_image_tags(kustomization_text)
    newer_tags: list[str] = []
    for img in cleaned_images:
        pinned = pins.get(img)
        if not pinned:
            return None
        pinned_ver = _parse_release_tag_tuple(pinned)
        if pinned_ver is None or pinned_ver[0] != target_ver[0] or pinned_ver[1:] <= target_ver[1:]:
            return None
        newer_tags.append(pinned)
    return newer_tags[0] if newer_tags else None


def _overlay_pins_match_tag(
    kustomization_text: str,
    images: Sequence[str],
    tag: str,
) -> bool:
    cleaned_tag = (tag or "").strip()
    cleaned_images = [_image_short_name(str(img)) for img in images if str(img or "").strip()]
    if not kustomization_text or not cleaned_tag or not cleaned_images:
        return False
    pins = _parse_kustomization_image_tags(kustomization_text)
    return all(pins.get(img) == cleaned_tag for img in cleaned_images)


def _extract_revision_sha(revision: str) -> str:
    rev = (revision or "").strip()
    m = re.search(r"sha1:([0-9a-f]{7,40})", rev, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    m2 = re.search(r"([0-9a-f]{40})", rev, re.IGNORECASE)
    if m2:
        return m2.group(1).lower()
    return rev


def verify_stage_rollout(
    stage: Mapping[str, Any],
    *,
    kube_merge_sha: str,
    kube_repo: Path,
    kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> RolloutCheckResult:
    """Read-only kubectl check of Flux Kustomization(s) and app namespace workloads."""
    if kubectl_runner is not None:
        run = kubectl_runner
    else:
        kubectl_env = build_kubectl_env()
        run = lambda args: _run_cmd(["kubectl", *args], timeout=15.0, env=kubectl_env)
    targets: list[dict[str, str]] = [
        {
            "cluster": str(stage.get("cluster") or "bay"),
            "kustomization": str(stage.get("kustomization") or ""),
            "namespace": str(stage.get("namespace") or stage.get("kustomization") or ""),
        }
    ]
    for extra in stage.get("also_verify") or []:
        if isinstance(extra, Mapping) and extra.get("cluster") and extra.get("kustomization"):
            targets.append(
                {
                    "cluster": str(extra["cluster"]),
                    "kustomization": str(extra["kustomization"]),
                    "namespace": str(extra.get("namespace") or extra["kustomization"]),
                }
            )

    ready_notes: list[str] = []
    pending_notes: list[str] = []

    for tgt in targets:
        ctx = tgt["cluster"]
        ks = tgt["kustomization"]
        ns = tgt["namespace"]
        if not ks:
            continue

        ks_proc = run(
            [
                "--context",
                ctx,
                "-n",
                "flux-system",
                "get",
                "kustomization",
                ks,
                "-o",
                "json",
                f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}",
            ]
        )
        if ks_proc.returncode != 0:
            err = (ks_proc.stderr or ks_proc.stdout or "kubectl error").strip().splitlines()[-1][:140]
            pending_notes.append(f"{ctx}/{ks}: kubectl error ({err})")
            continue
        try:
            ks_obj = json.loads(ks_proc.stdout)
        except ValueError:
            pending_notes.append(f"{ctx}/{ks}: invalid JSON from kubectl")
            continue

        ks_status = ks_obj.get("status") if isinstance(ks_obj.get("status"), Mapping) else {}
        applied_rev = str(ks_status.get("lastAppliedRevision") or "")
        applied_sha = _extract_revision_sha(applied_rev)
        conds = ks_status.get("conditions") if isinstance(ks_status.get("conditions"), list) else []
        ready_cond = next(
            (c for c in conds if isinstance(c, Mapping) and c.get("type") == "Ready"),
            None,
        )
        ready_status = str(ready_cond.get("status") or "") if ready_cond else ""
        ready_reason = str(ready_cond.get("reason") or "") if ready_cond else ""
        ready_msg = str(ready_cond.get("message") or "") if ready_cond else ""

        rev_ok = _is_ancestor_in_repo(kube_repo, kube_merge_sha, applied_sha) if kube_merge_sha else bool(applied_sha)
        if ready_status == "False" and ready_reason in _FLUX_FATAL_REASONS:
            return RolloutCheckResult(
                state="failed",
                detail=f"{ctx}/ks/{ks} {ready_reason}: {ready_msg[:180]}",
            )
        if not rev_ok or ready_status != "True":
            pending_notes.append(
                f"{ctx}/ks/{ks} rev={applied_sha[:10] or 'none'} ready={ready_status or 'Unknown'} ({ready_reason or 'reconciling'})"
            )
            continue

        # Check Deployments and StatefulSets in target namespace.
        if ns:
            wl_proc = run(
                [
                    "--context",
                    ctx,
                    "-n",
                    ns,
                    "get",
                    "deploy,statefulset",
                    "-o",
                    "json",
                    f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}",
                ]
            )
            if wl_proc.returncode != 0:
                err = (wl_proc.stderr or wl_proc.stdout or "kubectl error").strip().splitlines()[-1][:140]
                pending_notes.append(f"{ctx}/{ns}: workload query error ({err})")
                continue
            try:
                wl_items = (json.loads(wl_proc.stdout) or {}).get("items") or []
            except ValueError:
                pending_notes.append(f"{ctx}/{ns}: invalid workload JSON")
                continue

            unready_wls: list[str] = []
            for item in wl_items:
                if not isinstance(item, Mapping):
                    continue
                meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
                spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
                st = item.get("status") if isinstance(item.get("status"), Mapping) else {}
                desired = int(spec.get("replicas", 1) if spec.get("replicas") is not None else 1)
                if desired <= 0:
                    continue
                ready_rep = int(st.get("readyReplicas") or 0)
                updated_rep = int(st.get("updatedReplicas") or 0)
                gen = int(meta.get("generation") or 0)
                obs_gen = int(st.get("observedGeneration") or 0)
                if obs_gen < gen or ready_rep < desired or updated_rep < desired:
                    unready_wls.append(f"{meta.get('name')}({ready_rep}/{desired})")

            # Check pods for crashloop / image pull failures.
            pod_proc = run(
                [
                    "--context",
                    ctx,
                    "-n",
                    ns,
                    "get",
                    "pods",
                    "-o",
                    "json",
                    f"--request-timeout={DEFAULT_KUBECTL_TIMEOUT}",
                ]
            )
            if pod_proc.returncode == 0:
                try:
                    pods = (json.loads(pod_proc.stdout) or {}).get("items") or []
                except ValueError:
                    pods = []
                for pod in pods:
                    if not isinstance(pod, Mapping):
                        continue
                    pname = str((pod.get("metadata") or {}).get("name") or "pod")
                    pst = pod.get("status") if isinstance(pod.get("status"), Mapping) else {}
                    for bucket in ("initContainerStatuses", "containerStatuses"):
                        for cs in pst.get(bucket) or []:
                            if not isinstance(cs, Mapping):
                                continue
                            waiting = (cs.get("state") or {}).get("waiting")
                            if isinstance(waiting, Mapping):
                                reason = str(waiting.get("reason") or "")
                                if reason in _BAD_POD_WAITING_REASONS:
                                    msg = str(waiting.get("message") or "")[:140]
                                    return RolloutCheckResult(
                                        state="failed",
                                        detail=f"{ctx}/{ns} pod {pname}: {reason} {msg}".strip(),
                                    )

            if unready_wls:
                pending_notes.append(f"{ctx}/{ns} rolling: {', '.join(unready_wls[:4])}")
                continue

        ready_notes.append(f"{ctx}/{ks}@{applied_sha[:10]} OK")

    if pending_notes:
        return RolloutCheckResult(state="pending", detail="; ".join(pending_notes))
    return RolloutCheckResult(state="ready", detail="; ".join(ready_notes) or "rollout verified")


def read_boot_id() -> str:
    """Return a stable identifier for the current OS boot, never raising."""
    try:
        raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if raw:
            return raw
    except OSError:
        pass
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                val = line.split(None, 1)[1].strip()
                if val:
                    return f"btime:{val}"
    except OSError:
        pass
    return "unknown"


def _pid_alive(
    pid: int | None,
    *,
    boot_id: str | None = None,
    current_boot_id: str | None = None,
) -> bool:
    if pid is None or pid <= 0:
        return False
    if boot_id:
        cur = current_boot_id if current_boot_id is not None else read_boot_id()
        if cur and boot_id != cur:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_deploy_pid(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        return
    except OSError:
        pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def _is_outdated_pull(pr: Mapping[str, Any]) -> bool:
    merge_base = str(pr.get("merge_base") or "").strip()
    base = pr.get("base")
    base_sha = str(base.get("sha") or "").strip() if isinstance(base, Mapping) else ""
    return bool(merge_base and base_sha and merge_base != base_sha)


def _pr_age_seconds(pr: Mapping[str, Any], *, now: float | None = None) -> float | None:
    raw = str(pr.get("created_at") or "").strip()
    if not raw:
        return None
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        ref = time.time() if now is None else now
        return max(0.0, ref - created.timestamp())
    except ValueError:
        return None


def _parse_bump_log(log_path: Path, kube_repo: Path) -> tuple[int | None, str | None, str | None]:
    if not log_path.is_file():
        return None, None, None
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, None
    pr_num: int | None = None
    pr_url: str | None = None
    merge_sha: str | None = None
    for m in _PR_LINE_RE.finditer(text):
        pr_num = int(m.group(1))
        pr_url = m.group(2).rstrip(".,)")
    for m in _MERGED_SHA_RE.finditer(text):
        merge_sha = m.group(1).lower()
    if merge_sha and len(merge_sha) < 40 and kube_repo.is_dir():
        _git_fetch(kube_repo, "--quiet", "origin", "master", timeout=DEFAULT_GIT_FETCH_TIMEOUT_S)
        full = _git(kube_repo, "rev-parse", "--verify", merge_sha)
        if full.returncode == 0 and full.stdout.strip():
            merge_sha = full.stdout.strip().lower()
    return pr_num, pr_url, merge_sha


def _make_release_id(repo_name: str, commit_sha: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", repo_name.lower()).strip("-")[:24] or "repo"
    return f"{slug}-{commit_sha[:8]}"


class ReleaseWatcher:
    """Deterministic post-merge CI, kube-lvl47 deploy, and Flux rollout controller."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        herdr: HerdrClient | None = None,
        config_path: Path | None = None,
        releases_config_path: Path | None = None,
        releases_config: ReleasesConfig | None = None,
        kube_repo_override: Path | None = None,
        client_factory: Callable[[str], ForgejoClient] | None = None,
        kubectl_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        deploy_launcher: Callable[[ReleaseRecord, dict[str, Any], Path, Path], int] | None = None,
        ci_log_collector: Callable[..., dict[str, Any]] | None = None,
        ci_bridge_client: Any = None,
        post_merge_ci_fallback_poll: float = 120.0,
        poll_interval: float = DEFAULT_RELEASE_POLL_INTERVAL,
        post_merge_ci_supersede_grace: float = DEFAULT_POST_MERGE_CI_SUPERSEDE_GRACE,
        post_merge_ci_no_status_timeout: float = DEFAULT_POST_MERGE_CI_NO_STATUS_TIMEOUT,
        post_merge_ci_timeout: float = DEFAULT_POST_MERGE_CI_TIMEOUT,
        autodeploy_timeout: float = DEFAULT_AUTODEPLOY_TIMEOUT,
        deploying_timeout: float = DEFAULT_DEPLOYING_TIMEOUT,
        deploying_queue_timeout: float = DEFAULT_DEPLOYING_QUEUE_TIMEOUT,
        rollout_timeout: float = DEFAULT_ROLLOUT_TIMEOUT,
        dry_run: bool = False,
    ) -> None:
        self.ledger = ledger
        self.herdr = herdr or HerdrClient(dry_run=dry_run)
        self.config_path = config_path
        if releases_config_path is not None:
            self.releases_config_path: Path | None = releases_config_path
        elif config_path is not None and config_path.resolve() != DEFAULT_DEPLOY_TARGETS_PATH.resolve():
            self.releases_config_path = config_path.parent / "releases.json"
        else:
            self.releases_config_path = None
        self._explicit_releases_config = releases_config
        self.kube_repo_override = kube_repo_override
        self._client_factory = client_factory
        self._kubectl_runner = kubectl_runner
        self._deploy_launcher = deploy_launcher
        self._ci_log_collector = ci_log_collector
        self._ci_bridge_client = ci_bridge_client
        self._ci_bridge_auto_checked = False
        self._ci_bridge_auto_client: Any = None
        self.post_merge_ci_fallback_poll = max(1.0, float(post_merge_ci_fallback_poll))
        self._ci_bridge_state: dict[str, dict[str, Any]] = {}
        self.poll_interval = poll_interval
        self.post_merge_ci_supersede_grace = post_merge_ci_supersede_grace
        self.post_merge_ci_no_status_timeout = post_merge_ci_no_status_timeout
        self.post_merge_ci_timeout = post_merge_ci_timeout
        self.autodeploy_timeout = autodeploy_timeout
        self.deploying_timeout = deploying_timeout
        self.deploying_queue_timeout = deploying_queue_timeout
        self.rollout_timeout = rollout_timeout
        self.dry_run = dry_run
        self._clients: dict[str, ForgejoClient] = {}
        self._last_tick_mono: float = 0.0

    def _get_releases_config(self) -> ReleasesConfig:
        if self._explicit_releases_config is not None:
            return self._explicit_releases_config
        return load_releases_config(config_path=self.releases_config_path)

    def _state_logs_dir(self) -> Path:
        base = self.ledger.db_path.parent if self.ledger.db_path else DEFAULT_DB_PATH.parent
        d = base / "release-logs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _get_client(self, api_base: str) -> ForgejoClient:
        key = api_base.rstrip("/")
        if key not in self._clients:
            if self._client_factory is not None:
                self._clients[key] = self._client_factory(key)
            else:
                self._clients[key] = ForgejoClient(key, load_forgejo_token())
        return self._clients[key]

    def _resolve_repo_api(self, repo_root: Path, existing_slug: str | None = None) -> tuple[str, str]:
        url_proc = _git(repo_root, "remote", "get-url", "origin")
        if url_proc.returncode != 0 or not url_proc.stdout.strip():
            raise RuntimeError(f"Cannot resolve origin remote for {repo_root}")
        return parse_forgejo_remote(url_proc.stdout.strip(), repo_override=existing_slug)

    def _notify_once(
        self,
        rel: ReleaseRecord,
        key: str,
        title: str,
        body: str,
        *,
        sound: str = "request",
        space_name: str | None = "factory-deployments",
    ) -> ReleaseRecord:
        if rel.last_notified_key == key:
            return rel
        try:
            self.herdr.notification_show(title, body=body, sound=sound, space_name=space_name)
        except Exception:
            pass
        return self.ledger.update_release(rel.release_id, last_notified_key=key)

    def track_release(
        self,
        repo_path: str | Path,
        commit_sha: str | None = None,
        *,
        lane_id: str | None = None,
        issue_id: str | None = None,
        pr_number: int | None = None,
        pr_url: str | None = None,
        force: bool = False,
    ) -> ReleaseRecord | None:
        """Create (or return existing) release record for a merged default-branch commit."""
        policy = resolve_repo_policy(repo_path)
        if not policy.has_ci and not force:
            return None
        repo_root = Path(policy.repo_root)
        sha = (commit_sha or "").strip()
        if not sha:
            rev = _git(repo_root, "rev-parse", f"origin/{policy.default_branch}")
            if rev.returncode != 0 or not rev.stdout.strip():
                rev = _git(repo_root, "rev-parse", "HEAD")
            sha = rev.stdout.strip()
        if not sha:
            raise RuntimeError(f"Could not resolve commit SHA in {repo_root}")

        existing = self.ledger.find_release_by_commit(policy.repo_name, sha)
        if existing is not None:
            return existing

        repo_slug: str | None = None
        try:
            _, repo_slug = self._resolve_repo_api(repo_root)
        except Exception:
            repo_slug = None

        target = resolve_deploy_target(
            policy.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        trigger_matched = commit_matches_trigger_paths(
            repo_root, sha, target.trigger_paths, base_branch=policy.default_branch
        )
        effective_trigger_matched = force or trigger_matched
        stages = list(target.stages) if effective_trigger_matched else []
        deploy_mode = target.deploy_mode if effective_trigger_matched else "none"
        risk_flags = detect_risk_flags(repo_root, sha)
        release_id = _make_release_id(policy.repo_name, sha)
        if self.ledger.get_release(release_id) is not None:
            release_id = f"{release_id}-{int(time.time()) % 10000}"

        skip_untriggered = bool(not force and target.trigger_paths and not trigger_matched)
        skip_pr_only = (
            not force
            and policy.has_ci
            and not policy.has_push_ci
            and deploy_mode == "none"
        )
        skip_release_wait = skip_pr_only or skip_untriggered
        rel = self.ledger.create_release(
            release_id=release_id,
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=str(repo_root),
            repo_name=policy.repo_name,
            repo_slug=repo_slug,
            base_branch=policy.default_branch,
            commit_sha=sha,
            pr_number=pr_number,
            pr_url=pr_url,
            status="skipped" if skip_release_wait else "post_merge_ci",
            ci_state="skipped" if skip_release_wait else "pending",
            risk_flags=risk_flags,
            stages=stages,
            deploy_mode=deploy_mode,
        )
        if skip_release_wait:
            detail = (
                f"Commit {sha[:10]} did not touch trigger_paths ({', '.join(target.trigger_paths)}); skipping deploy"
                if skip_untriggered
                else "PR-only CI repository (no push workflow); skipping post_merge_ci wait"
            )
            rel = self.ledger.update_release(
                rel.release_id,
                rollout_detail=detail,
                completed_at=time.time(),
            )
            self.ledger.record_event(
                "release_skipped",
                {
                    "release_id": rel.release_id,
                    "repo_name": rel.repo_name,
                    "commit_sha": rel.commit_sha,
                    "reason": detail,
                },
                lane_id=lane_id,
            )
            return rel
        self.ledger.record_event(
            "release_tracked",
            {
                "release_id": rel.release_id,
                "repo_name": rel.repo_name,
                "commit_sha": rel.commit_sha,
                "deploy_mode": rel.deploy_mode,
                "stages": len(rel.stages),
                "risk_flags": rel.risk_flags,
            },
            lane_id=lane_id,
        )
        return rel

    def find_release(self, target: str) -> ReleaseRecord | None:
        direct = self.ledger.get_release(target)
        if direct is not None:
            return direct
        for rel in self.ledger.list_releases(active_only=False):
            if rel.lane_id == target or rel.issue_id == target or rel.commit_sha.startswith(target):
                return rel
        return None

    def _has_other_running_deploy(self, exclude_release_id: str) -> bool:
        cur_boot = read_boot_id()
        for other in self.ledger.list_releases(active_only=True):
            if other.release_id == exclude_release_id:
                continue
            if other.status == "deploying" and _pid_alive(
                other.deploy_pid,
                boot_id=other.deploy_boot_id,
                current_boot_id=cur_boot,
            ):
                return True
        return False

    def approve_deploy(
        self,
        target: str,
        *,
        trigger: str = "manual",
        auto_reason: str | None = None,
    ) -> ReleaseRecord:
        """Start background kube-lvl47 bump-image.sh deployment for the release's current stage."""
        rel = self.find_release(target)
        if rel is None:
            raise KeyError(f"Unknown release: {target}")
        if rel.status not in ("await_deploy_approval", "deploy_failed"):
            raise RuntimeError(
                f"Release {rel.release_id} is in status {rel.status!r}; expected 'await_deploy_approval' or 'deploy_failed'."
            )
        stage = rel.current_stage
        if stage is None:
            raise RuntimeError(f"Release {rel.release_id} has no deploy stage at index {rel.current_stage_idx}.")
        stage_tag = stage_image_tag(rel, stage)
        if not stage_tag:
            raise RuntimeError(f"Release {rel.release_id} has no resolved tag to deploy.")

        resolved = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        kube_repo = resolved.kube_repo
        overlay = str(stage.get("overlay") or "")
        images = [str(i) for i in (stage.get("images") or []) if str(i).strip()]
        if not overlay or not images:
            raise RuntimeError(f"Stage {stage.get('name')} is missing overlay or images.")

        prev_pins = read_overlay_pins(kube_repo, overlay, images)
        rollback_cmd = build_rollback_command(
            kube_repo,
            overlay,
            prev_pins,
            repo_name=rel.repo_name,
            failed_tag=stage_tag,
        )

        logs_dir = self._state_logs_dir()
        log_path = logs_dir / f"{rel.release_id}-stage{rel.current_stage_idx}.log"
        exit_path = Path(str(log_path) + ".exit")
        try:
            exit_path.unlink(missing_ok=True)
        except OSError:
            pass

        next_deploy_mode = "auto_factory" if trigger == "auto_config" else rel.deploy_mode
        extra_ev: dict[str, Any] = {"trigger": trigger}
        if auto_reason:
            extra_ev["auto_reason"] = auto_reason

        if self._has_other_running_deploy(rel.release_id):
            rel = self.ledger.update_release(
                rel.release_id,
                status="deploying",
                deploy_mode=next_deploy_mode,
                deploy_pid=None,
                deploy_boot_id=None,
                deploy_log_path=str(log_path),
                previous_pins=prev_pins,
                rollback_cmd=rollback_cmd,
                error_summary=None,
                rollout_detail=f"{QUEUED_DETAIL_PREFIX}{overlay} ({stage_tag})",
            )
            self.ledger.record_event(
                "release_deploy_queued",
                {
                    "release_id": rel.release_id,
                    "stage": stage.get("name"),
                    "overlay": overlay,
                    "tag": stage_tag,
                    "log_path": str(log_path),
                    "reason": "serialized_kube_repo_deploy",
                    **extra_ev,
                },
                lane_id=rel.lane_id,
            )
            return rel

        if rel.status == "deploy_failed":
            log_tail = ""
            if rel.deploy_log_path and Path(rel.deploy_log_path).is_file():
                try:
                    log_tail = "\n".join(Path(rel.deploy_log_path).read_text(encoding="utf-8", errors="replace").splitlines()[-60:])
                except OSError:
                    log_tail = ""
            wt = extract_resumable_ship_worktree(rel.error_summary, log_tail, kube_repo=kube_repo)
            bump_branch = extract_bump_branch_name(rel.error_summary, log_tail, worktree=wt)
            if bump_branch:
                self._cleanup_stale_bump_branch_and_worktree(kube_repo, branch=bump_branch, worktree=wt)

        if self._deploy_launcher is not None:
            pid: int | None = self._deploy_launcher(rel, stage, kube_repo, log_path)
        else:
            pid = self._spawn_bump_script(rel, stage, kube_repo, log_path, exit_path)
            if pid is None:
                if not is_watch_running(self.ledger.db_path):
                    raise RuntimeError(
                        "Cannot detach bump-image.sh inside hc exec: systemd-run --user is unavailable "
                        "and factory-ctl watch is not running."
                    )
                rel = self.ledger.update_release(
                    rel.release_id,
                    status="deploying",
                    deploy_mode=next_deploy_mode,
                    deploy_pid=None,
                    deploy_boot_id=None,
                    deploy_log_path=str(log_path),
                    previous_pins=prev_pins,
                    rollback_cmd=rollback_cmd,
                    error_summary=None,
                    rollout_detail=f"{QUEUED_DETAIL_PREFIX}{overlay} ({stage_tag})",
                )
                self.ledger.record_event(
                    "release_deploy_queued",
                    {
                        "release_id": rel.release_id,
                        "stage": stage.get("name"),
                        "overlay": overlay,
                        "tag": stage_tag,
                        "log_path": str(log_path),
                        **extra_ev,
                    },
                    lane_id=rel.lane_id,
                )
                return rel

        rel = self.ledger.update_release(
            rel.release_id,
            status="deploying",
            deploy_mode=next_deploy_mode,
            deploy_pid=pid,
            deploy_boot_id=read_boot_id() if pid is not None else None,
            deploy_log_path=str(log_path),
            previous_pins=prev_pins,
            rollback_cmd=rollback_cmd,
            error_summary=None,
            rollout_detail=f"Running bump-image.sh for {overlay} ({stage_tag})",
        )
        self.ledger.record_event(
            "release_deploy_started",
            {
                "release_id": rel.release_id,
                "stage": stage.get("name"),
                "overlay": overlay,
                "tag": stage_tag,
                "pid": pid,
                "log_path": str(log_path),
                **extra_ev,
            },
            lane_id=rel.lane_id,
        )
        return rel

    def _auto_trigger_deploy(
        self,
        rel: ReleaseRecord,
        stage: Mapping[str, Any],
        *,
        reason: str,
    ) -> ReleaseRecord:
        try:
            return self.approve_deploy(
                rel.release_id,
                trigger="auto_config",
                auto_reason=reason,
            )
        except Exception as exc:
            summary = f"Auto-deploy failed to start ({reason}): {exc}"
            failed = self.ledger.update_release(
                rel.release_id,
                status="deploy_failed",
                deploy_mode="auto_factory",
                deploy_pid=None,
                deploy_boot_id=None,
                error_summary=summary,
            )
            return self._notify_once(
                failed,
                f"auto_deploy_start_failed:{rel.current_stage_idx}:{rel.tag or rel.commit_sha[:8]}",
                f"Auto-deploy failed: {rel.repo_name} {rel.tag or ''}".strip(),
                summary,
                sound="request",
            )

    def _spawn_release_command(
        self,
        rel: ReleaseRecord,
        *,
        shell_cmd: str,
        cwd: Path,
        log_path: Path,
        exit_path: Path,
    ) -> int | None:
        pid_path = Path(str(log_path) + ".pid")
        for stale_path in (pid_path, exit_path):
            try:
                stale_path.unlink(missing_ok=True)
            except OSError:
                pass
        wrapper = (
            f"exec > {shlex.quote(str(log_path))} 2>&1; "
            f"printf '%s\\n' \"$$\" > {shlex.quote(str(pid_path))}; "
            f"{shell_cmd}; rc=$?; "
            f"printf '%s\\n' \"$rc\" > {shlex.quote(str(exit_path))}; "
            f"exit \"$rc\""
        )

        if shutil.which("systemd-run") and os.environ.get(DEFAULT_NO_SYSTEMD_RUN_ENV) != "1":
            env = os.environ.copy()
            if not env.get("XDG_RUNTIME_DIR"):
                runtime_dir = Path(f"/run/user/{os.getuid()}")
                if runtime_dir.is_dir():
                    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
            safe_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", rel.release_id).strip("-") or "release"
            unit_name = f"factory-release-{safe_id}-s{rel.current_stage_idx}-{uuid.uuid4().hex[:6]}"
            proc_run = subprocess.run(
                [
                    "systemd-run",
                    "--user",
                    "--unit",
                    unit_name,
                    "--collect",
                    "--working-directory",
                    str(cwd),
                    "--",
                    "bash",
                    "-c",
                    wrapper,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )
            if proc_run.returncode == 0:
                show_proc = subprocess.run(
                    ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit_name],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )
                if show_proc.returncode == 0:
                    raw_pid = show_proc.stdout.strip()
                    if raw_pid.isdigit() and int(raw_pid) > 0:
                        return int(raw_pid)
                if pid_path.is_file():
                    try:
                        raw_pid = pid_path.read_text(encoding="utf-8").strip()
                        if raw_pid.isdigit() and int(raw_pid) > 0:
                            return int(raw_pid)
                    except OSError:
                        pass
                if exit_path.is_file():
                    return 0
                return 0

        if os.environ.get(DEFAULT_REMOTE_EXEC_ENV) == "1":
            return None

        proc = subprocess.Popen(
            ["bash", "-c", wrapper],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return int(proc.pid)

    def _spawn_bump_script(
        self,
        rel: ReleaseRecord,
        stage: Mapping[str, Any],
        kube_repo: Path,
        log_path: Path,
        exit_path: Path,
    ) -> int | None:
        script = kube_repo / "scripts/bump-image.sh"
        if not script.is_file():
            raise RuntimeError(f"kube-lvl47 bump script not found: {script}")
        overlay = str(stage["overlay"])
        images = [str(i) for i in stage["images"]]
        stage_tag = stage_image_tag(rel, stage)
        note = f"factory release {rel.release_id}: {rel.repo_name}@{rel.commit_sha[:12]} ({stage_tag})"
        cmd_parts = [
            "bash",
            str(script),
            "--overlay",
            overlay,
            *[f"{img}={stage_tag}" for img in images],
            "--note",
            note,
        ]
        quoted_cmd = " ".join(shlex.quote(p) for p in cmd_parts)
        return self._spawn_release_command(
            rel,
            shell_cmd=quoted_cmd,
            cwd=kube_repo,
            log_path=log_path,
            exit_path=exit_path,
        )

    def _spawn_resume_ship_script(
        self,
        rel: ReleaseRecord,
        worktree_path: Path,
        kube_repo: Path,
        log_path: Path,
        exit_path: Path,
    ) -> int | None:
        cmd = (
            f"bash scripts/ship.sh; ship_rc=$?; "
            f"if [ \"$ship_rc\" -eq 0 ]; then "
            f"git -C {shlex.quote(str(kube_repo))} worktree remove --force {shlex.quote(str(worktree_path))} >/dev/null 2>&1 || true; "
            f"fi; (exit \"$ship_rc\")"
        )
        return self._spawn_release_command(
            rel,
            shell_cmd=cmd,
            cwd=worktree_path,
            log_path=log_path,
            exit_path=exit_path,
        )

    def skip_release(self, target: str, *, reason: str = "skipped_by_user") -> ReleaseRecord:
        rel = self.find_release(target)
        if rel is None:
            raise KeyError(f"Unknown release: {target}")
        updated = self.ledger.update_release(
            rel.release_id,
            status="skipped",
            rollout_detail=reason,
            completed_at=time.time(),
        )
        self.ledger.record_event(
            "release_skipped",
            {"release_id": rel.release_id, "reason": reason, "manual": True},
            lane_id=rel.lane_id,
        )
        return updated

    def recheck_release(self, target: str) -> ReleaseRecord:
        rel = self.find_release(target)
        if rel is None:
            raise KeyError(f"Unknown release: {target}")
        if rel.status == "ci_failed":
            next_status = "post_merge_ci"
            updates: dict[str, Any] = {
                "status": next_status,
                "ci_state": "pending",
                "failed_checks": [],
                "verifying_rollout_started_at": None,
                "error_summary": None,
                "last_notified_key": None,
            }
        elif rel.status == "rollout_failed":
            next_status = "verifying_rollout"
            updates = {
                "status": next_status,
                "verifying_rollout_started_at": time.time(),
                "error_summary": None,
                "last_notified_key": None,
            }
        elif rel.status == "deploy_failed":
            stage = rel.current_stage
            is_auto = rel.deploy_mode == "auto_watch" or bool(stage and stage.get("auto_deploy"))
            next_status = "watching_autodeploy" if is_auto else "await_deploy_approval"
            updates = {
                "status": next_status,
                "verifying_rollout_started_at": None,
                "error_summary": None,
                "last_notified_key": None,
            }
        else:
            return rel
        updated = self.ledger.update_release(rel.release_id, **updates)
        self.ledger.record_event(
            "release_recheck",
            {"release_id": rel.release_id, "to_status": next_status},
            lane_id=rel.lane_id,
        )
        return updated

    def _stage_elapsed_seconds(self, rel: ReleaseRecord, event_kinds: tuple[str, ...]) -> float:
        anchor = rel.created_at
        try:
            for kind in event_kinds:
                for ev in self.ledger.list_events(lane_id=rel.lane_id, kind=kind):
                    if ev.payload.get("release_id") == rel.release_id and ev.created_at > anchor:
                        anchor = ev.created_at
        except Exception:
            pass
        return max(0.0, time.time() - anchor)

    def _start_verifying_rollout(
        self,
        rel: ReleaseRecord,
        *,
        kube_merge_sha: str | None,
        rollout_detail: str,
        **extra_fields: Any,
    ) -> ReleaseRecord:
        now = time.time()
        self.ledger.record_event(
            "release_rollout_started",
            {
                "release_id": rel.release_id,
                "stage_idx": rel.current_stage_idx,
                "kube_merge_sha": kube_merge_sha or "",
            },
            lane_id=rel.lane_id,
        )
        return self.ledger.update_release(
            rel.release_id,
            status="verifying_rollout",
            verifying_rollout_started_at=now,
            kube_merge_sha=kube_merge_sha,
            rollout_detail=rollout_detail,
            **extra_fields,
        )

    def _rollout_elapsed_seconds(self, rel: ReleaseRecord) -> tuple[ReleaseRecord, float]:
        if rel.verifying_rollout_started_at is not None:
            return rel, max(0.0, time.time() - float(rel.verifying_rollout_started_at))
        started_at: float | None = None
        try:
            stage_entered_at = 0.0
            for ev in self.ledger.list_events(lane_id=rel.lane_id, kind="release_stage_entered"):
                if ev.payload.get("release_id") == rel.release_id and ev.created_at > stage_entered_at:
                    stage_entered_at = ev.created_at
            for ev in self.ledger.list_events(lane_id=rel.lane_id, kind="release_rollout_started"):
                if (
                    ev.payload.get("release_id") == rel.release_id
                    and ev.payload.get("stage_idx") in (None, rel.current_stage_idx)
                    and ev.created_at >= stage_entered_at
                    and (started_at is None or ev.created_at > started_at)
                ):
                    started_at = ev.created_at
            for ev in self.ledger.list_events(lane_id=rel.lane_id, kind="release_recheck"):
                if (
                    ev.payload.get("release_id") == rel.release_id
                    and ev.payload.get("to_status") == "verifying_rollout"
                    and ev.created_at >= stage_entered_at
                    and (started_at is None or ev.created_at > started_at)
                ):
                    started_at = ev.created_at
        except Exception:
            pass
        if started_at is None:
            started_at = time.time()
        rel = self.ledger.update_release(rel.release_id, verifying_rollout_started_at=started_at)
        return rel, max(0.0, time.time() - started_at)

    def _enter_stage(self, rel: ReleaseRecord, stage_idx: int) -> ReleaseRecord:
        if stage_idx >= len(rel.stages):
            rel = self.ledger.update_release(
                rel.release_id,
                status="deployed",
                verifying_rollout_started_at=None,
                completed_at=time.time(),
                error_summary=None,
            )
            rel = self._notify_once(
                rel,
                f"deployed:{rel.tag or rel.commit_sha[:8]}",
                f"Deployed: {rel.repo_name} {rel.tag or rel.commit_sha[:8]}",
                f"All {len(rel.stages)} stage(s) healthy. {rel.rollout_detail or ''}".strip(),
                sound="done",
            )
            return rel

        stage = rel.stages[stage_idx]
        self.ledger.record_event(
            "release_stage_entered",
            {"release_id": rel.release_id, "stage_idx": stage_idx, "stage": stage.get("name")},
            lane_id=rel.lane_id,
        )
        stage_tag = stage_image_tag(rel, stage) or rel.tag or ""
        if stage.get("auto_deploy"):
            return self.ledger.update_release(
                rel.release_id,
                current_stage_idx=stage_idx,
                status="watching_autodeploy",
                deploy_mode="auto_watch",
                verifying_rollout_started_at=None,
                kube_pr_number=None,
                kube_pr_url=None,
                kube_merge_sha=None,
                rollout_detail=f"Watching auto-deploy PR for {stage.get('overlay')} ({stage_tag})",
            )

        eligible, auto_reason = should_auto_deploy_stage(rel, stage, self._get_releases_config())
        if eligible and not (self.dry_run and self._deploy_launcher is None):
            rel = self.ledger.update_release(
                rel.release_id,
                current_stage_idx=stage_idx,
                status="await_deploy_approval",
                deploy_mode="auto_factory",
                verifying_rollout_started_at=None,
                kube_pr_number=None,
                kube_pr_url=None,
                kube_merge_sha=None,
                rollout_detail=f"Auto-deploying {stage.get('name')} ({stage.get('overlay')})",
            )
            return self._auto_trigger_deploy(rel, stage, reason=auto_reason)

        rel = self.ledger.update_release(
            rel.release_id,
            current_stage_idx=stage_idx,
            status="await_deploy_approval",
            deploy_mode="manual",
            verifying_rollout_started_at=None,
            kube_pr_number=None,
            kube_pr_url=None,
            kube_merge_sha=None,
            rollout_detail=f"Ready for {stage.get('name')} ({stage.get('overlay')})",
        )
        flags_txt = f" | risk: {', '.join(rel.risk_flags)}" if rel.risk_flags else " | no risk flags"
        hold_txt = " [auto-deploy on hold]" if stage.get("hold") else ""
        gate_txt = (
            f" | auto-deploy paused ({auto_reason})"
            if auto_reason.startswith(("high_risk_flags:", "stage_on_hold"))
            else ""
        )
        stage_label = f"{stage.get('name')} ({stage_idx + 1}/{len(rel.stages)})"
        body = (
            f"{rel.repo_name} {rel.tag or rel.commit_sha[:8]} CI green → {stage.get('overlay')} "
            f"[{stage_label}]{hold_txt}{flags_txt}{gate_txt}. "
            f"Run: factory-ctl release deploy {rel.release_id} | factory-ctl deployments --up | Ctrl+A r"
        )
        return self._notify_once(
            rel,
            f"approve:{stage_idx}:{rel.tag or rel.commit_sha[:8]}",
            f"Deploy ready: {rel.repo_name} {rel.tag or rel.commit_sha[:8]}",
            body,
            sound="request",
        )

    def _mark_post_merge_ci_stale(
        self,
        rel: ReleaseRecord,
        reason: str,
        *,
        repo_slug: str | None = None,
        ci_state: str | None = None,
        ci_checks: dict[str, str] | None = None,
        stages: list[dict[str, Any]] | None = None,
    ) -> ReleaseRecord:
        updates: dict[str, Any] = {
            "status": "skipped",
            "rollout_detail": reason,
            "error_summary": None,
            "completed_at": time.time(),
        }
        if repo_slug is not None:
            updates["repo_slug"] = repo_slug
        if ci_state is not None:
            updates["ci_state"] = ci_state
        if ci_checks is not None:
            updates["ci_checks"] = ci_checks
        if stages is not None:
            updates["stages"] = stages
        updated = self.ledger.update_release(rel.release_id, **updates)
        self.ledger.record_event(
            "release_skipped",
            {"release_id": rel.release_id, "reason": reason, "stale": True},
            lane_id=rel.lane_id,
        )
        return updated

    def _get_ci_bridge_client(self, client: Any) -> Any:
        if self._ci_bridge_client is not None:
            return self._ci_bridge_client
        if self.dry_run or not isinstance(client, ForgejoClient):
            return None
        if not self._ci_bridge_auto_checked:
            self._ci_bridge_auto_checked = True
            try:
                from .ci_bridge import CIBridgeClient, resolve_ci_reader_auth

                resolve_ci_reader_auth()
                self._ci_bridge_auto_client = CIBridgeClient()
            except Exception:
                self._ci_bridge_auto_client = None
        return self._ci_bridge_auto_client

    def wait_for_post_merge_ci_event(self, rel: ReleaseRecord, *, wait_seconds: float = 45.0) -> bool:
        """Long-poll `ci-event-bridge` for a post-merge CI webhook on `rel`."""
        if not rel.commit_sha:
            return False
        try:
            api_base, slug = self._resolve_repo_api(Path(rel.repo_root), rel.repo_slug)
            client = self._get_client(api_base)
        except Exception:
            return False
        bridge = self._get_ci_bridge_client(client)
        if bridge is None:
            return False
        st = self._ci_bridge_state.get(rel.release_id) or {}
        prev_seq = int(st.get("seq") or 0)
        chunk_s = max(1, min(45, int(wait_seconds)))
        try:
            snap = bridge.wait_chunk(
                slug,
                rel.commit_sha,
                since=prev_seq,
                wait_seconds=chunk_s,
            )
        except Exception:
            return False
        if not isinstance(snap, Mapping):
            return False
        new_seq = int(snap.get("seq") or 0) if isinstance(snap.get("seq"), int) else prev_seq
        updated_st = dict(st)
        updated_st["seq"] = max(prev_seq, new_seq)
        self._ci_bridge_state[rel.release_id] = updated_st
        return (not bool(snap.get("timed_out", True))) or (new_seq > prev_seq)

    def _tick_post_merge_ci(self, rel: ReleaseRecord) -> ReleaseRecord:
        repo_root = Path(rel.repo_root)
        elapsed = self._stage_elapsed_seconds(rel, ("release_recheck",))
        try:
            api_base, slug = self._resolve_repo_api(repo_root, rel.repo_slug)
            client = self._get_client(api_base)
            bridge = self._get_ci_bridge_client(client)
            now_mono = time.monotonic()
            bridge_seq_seen: int | None = None
            if bridge is not None and rel.commit_sha:
                try:
                    snap = bridge.get_status(slug, rel.commit_sha)
                    if isinstance(snap, Mapping):
                        st = self._ci_bridge_state.get(rel.release_id)
                        prev_seq = int(st.get("seq") or 0) if st else 0
                        last_polled_seq = int(st.get("last_polled_seq") or 0) if st else 0
                        last_poll = float(st.get("last_forgejo_poll_mono") or 0.0) if st else 0.0
                        new_seq = int(snap.get("seq") or 0) if isinstance(snap.get("seq"), int) else prev_seq
                        bridge_seq_seen = max(prev_seq, new_seq)
                        bridge_state = str(snap.get("state") or "").strip().lower()
                        if st is not None:
                            st["seq"] = bridge_seq_seen
                            if (
                                bridge_state == "pending"
                                and bridge_seq_seen == last_polled_seq
                                and (now_mono - last_poll) < self.post_merge_ci_fallback_poll
                                and elapsed < self.post_merge_ci_timeout
                                and (rel.ci_checks or elapsed < self.post_merge_ci_no_status_timeout)
                            ):
                                return rel
                except Exception:
                    pass
            combined = client.get_commit_status(slug, rel.commit_sha)
            cur_st = dict(self._ci_bridge_state.get(rel.release_id) or {"seq": 0, "last_polled_seq": 0})
            if bridge_seq_seen is not None:
                cur_st["seq"] = max(int(cur_st.get("seq") or 0), bridge_seq_seen)
                cur_st["last_polled_seq"] = max(int(cur_st.get("last_polled_seq") or 0), bridge_seq_seen)
            cur_st["last_forgejo_poll_mono"] = now_mono
            self._ci_bridge_state[rel.release_id] = cur_st
        except Exception as exc:
            if (
                elapsed >= self.post_merge_ci_supersede_grace
                and _is_commit_on_origin_branch(repo_root, rel.base_branch, rel.commit_sha) is False
            ):
                return self._mark_post_merge_ci_stale(
                    rel,
                    f"Stale post_merge_ci: commit {rel.commit_sha[:10]} not on origin/{rel.base_branch}",
                )
            if elapsed > self.post_merge_ci_timeout:
                return self._mark_post_merge_ci_stale(
                    rel,
                    f"Stale post_merge_ci: CI poll errored past {int(self.post_merge_ci_timeout // 60)}m ({str(exc)[:80]})",
                )
            return self.ledger.update_release(rel.release_id, rollout_detail=f"CI poll retry: {str(exc)[:120]}")

        ci_state, checks_map, failed = evaluate_push_ci(combined)
        if ci_state == "failure":
            summary = f"Post-merge CI failed: {', '.join(failed[:3])}"
            ci_hint = ""
            ci_report_path = ""
            if self._ci_log_collector is not None or (not self.dry_run and isinstance(client, ForgejoClient)):
                try:
                    collector = self._ci_log_collector
                    if collector is None:
                        from .forgejo_logs import collect_ci_failure_report

                        collector = collect_ci_failure_report
                    failed_urls = {
                        str(entry.get("context") or ""): str(entry.get("target_url") or "")
                        for entry in (combined.get("statuses") or [])
                        if isinstance(entry, Mapping)
                        and str(entry.get("context") or "") in failed
                        and str(entry.get("target_url") or "")
                    }
                    report = collector(
                        repo_slug=slug,
                        client=client,
                        commit_sha=rel.commit_sha,
                        failed_checks=failed,
                        check_urls=failed_urls,
                        output_dir=self._state_logs_dir(),
                        report_filename=f"{rel.release_id}-ci-failure.json",
                        logs_subdir=f"{rel.release_id}-ci-logs",
                    )
                    if isinstance(report, Mapping):
                        ci_report_path = str(report.get("report_path") or "")
                        for item in report.get("failed_tasks") or []:
                            if isinstance(item, Mapping) and (item.get("highlights") or []):
                                ci_hint = str(item["highlights"][0]).strip()[:160]
                                break
                        if not ci_hint and report.get("combined_summary"):
                            ci_hint = str(report["combined_summary"]).splitlines()[0][:160]
                except Exception:
                    pass
            if ci_hint:
                summary = f"{summary} — {ci_hint}"
            rel = self.ledger.update_release(
                rel.release_id,
                repo_slug=slug,
                status="ci_failed",
                ci_state="failure",
                ci_checks=checks_map,
                failed_checks=failed,
                error_summary=summary,
                rollout_detail=f"CI logs: {ci_report_path}" if ci_report_path else rel.rollout_detail,
            )
            log_note = f" | Logs: {ci_report_path}" if ci_report_path else ""
            return self._notify_once(
                rel,
                f"ci_failed:{rel.commit_sha[:12]}",
                f"Post-merge CI failed: {rel.repo_name}",
                f"{summary}{log_note} | Recheck after rerun: factory-ctl release recheck {rel.release_id}",
                sound="request",
            )

        if ci_state != "success":
            if not checks_map:
                if elapsed >= 60.0:
                    target = resolve_deploy_target(
                        rel.repo_name,
                        config_path=self.config_path,
                        kube_repo_override=self.kube_repo_override,
                    )
                    if target.trigger_paths and not commit_matches_trigger_paths(
                        repo_root, rel.commit_sha, target.trigger_paths, base_branch=rel.base_branch
                    ):
                        detail = (
                            f"Commit {rel.commit_sha[:10]} did not touch trigger_paths "
                            f"({', '.join(target.trigger_paths)}); skipping deploy"
                        )
                        updated = self.ledger.update_release(
                            rel.release_id,
                            repo_slug=slug,
                            status="skipped",
                            ci_state="skipped",
                            stages=[],
                            deploy_mode="none",
                            rollout_detail=detail,
                            error_summary=None,
                            completed_at=time.time(),
                        )
                        self.ledger.record_event(
                            "release_skipped",
                            {
                                "release_id": rel.release_id,
                                "repo_name": rel.repo_name,
                                "commit_sha": rel.commit_sha,
                                "reason": detail,
                                "trigger_paths_unmatched": True,
                            },
                            lane_id=rel.lane_id,
                        )
                        return updated
                if (
                    elapsed >= self.post_merge_ci_supersede_grace
                    and _is_commit_on_origin_branch(repo_root, rel.base_branch, rel.commit_sha) is False
                ):
                    return self._mark_post_merge_ci_stale(
                        rel,
                        f"Stale post_merge_ci: commit {rel.commit_sha[:10]} not on origin/{rel.base_branch}",
                        repo_slug=slug,
                    )
                if elapsed > self.post_merge_ci_no_status_timeout:
                    return self._mark_post_merge_ci_stale(
                        rel,
                        f"Stale post_merge_ci: no CI statuses after {int(self.post_merge_ci_no_status_timeout // 60)}m",
                        repo_slug=slug,
                    )
            elif elapsed > self.post_merge_ci_timeout:
                return self._mark_post_merge_ci_stale(
                    rel,
                    f"Stale post_merge_ci: CI still pending after {int(self.post_merge_ci_timeout // 60)}m",
                    repo_slug=slug,
                    ci_state="pending",
                    ci_checks=checks_map,
                )
            pending_cnt = sum(1 for v in checks_map.values() if v not in ("success", "skipped", "failure", "error"))
            detail = (
                f"Waiting for push CI ({len(checks_map) - pending_cnt}/{len(checks_map)} green)"
                if checks_map
                else "Waiting for post-merge CI statuses"
            )
            return self.ledger.update_release(
                rel.release_id,
                repo_slug=slug,
                ci_state="pending",
                ci_checks=checks_map,
                rollout_detail=detail,
            )

        # CI is green! Refresh deploy target & resolve tag if needed.
        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        stages = list(rel.stages)
        if not stages and target.stages and commit_matches_trigger_paths(
            repo_root, rel.commit_sha, target.trigger_paths, base_branch=rel.base_branch
        ):
            stages = list(target.stages)
        if not stages:
            return self.ledger.update_release(
                rel.release_id,
                repo_slug=slug,
                status="ci_green",
                ci_state="success",
                ci_checks=checks_map,
                rollout_detail=f"Post-merge CI green ({len(checks_map)} checks); no kube-lvl47 target",
                completed_at=time.time(),
            )

        tag_prefix = str(stages[0].get("tag_prefix") or "")
        tag = rel.tag or resolve_release_tag(
            repo_root,
            rel.commit_sha,
            strategy=target.tag_strategy,
            tag_prefix=tag_prefix,
            client=client,
            repo_slug=slug,
        )
        if not tag:
            if elapsed > self.post_merge_ci_timeout:
                return self._mark_post_merge_ci_stale(
                    rel,
                    f"Stale post_merge_ci: timed out after {int(self.post_merge_ci_timeout // 60)}m waiting for {target.tag_strategy} on {rel.commit_sha[:10]}",
                    repo_slug=slug,
                    ci_state="success",
                    ci_checks=checks_map,
                    stages=stages,
                )
            return self.ledger.update_release(
                rel.release_id,
                repo_slug=slug,
                ci_state="success",
                ci_checks=checks_map,
                stages=stages,
                rollout_detail=f"CI green; waiting for {target.tag_strategy} on {rel.commit_sha[:10]}",
            )

        rel = self.ledger.update_release(
            rel.release_id,
            repo_slug=slug,
            ci_state="success",
            ci_checks=checks_map,
            tag=tag,
            stages=stages,
            error_summary=None,
        )
        return self._enter_stage(rel, rel.current_stage_idx)

    def _autodeploy_pr_update_count(self, rel: ReleaseRecord) -> int:
        events = self.ledger.list_events(lane_id=rel.lane_id, kind="release_autodeploy_pr_updated", limit=50)
        count = 0
        for ev in events:
            payload = (ev.payload if hasattr(ev, "payload") else ev.get("payload")) or {}
            if (
                payload.get("release_id") == rel.release_id
                and int(payload.get("stage_idx", -1)) == rel.current_stage_idx
            ):
                count += 1
        return count

    def _try_unstick_autodeploy_pr(
        self,
        rel: ReleaseRecord,
        stage: Mapping[str, Any],
        client: Any,
        kube_slug: str,
        pr: Mapping[str, Any],
    ) -> str | None:
        if self.dry_run:
            return None
        eligible, _ = should_auto_deploy_stage(rel, stage, self._get_releases_config())
        if not eligible:
            return None
        if pr.get("mergeable") is False:
            return None
        if self._autodeploy_pr_update_count(rel) >= MAX_AUTODEPLOY_PR_UPDATES:
            return None

        pr_num = int(pr["number"])
        title = str(pr.get("title") or f"chore: auto-deploy PR #{pr_num}")
        body = str(pr.get("body") or "").rstrip("\n")

        if _is_outdated_pull(pr) and hasattr(client, "update_pull_branch"):
            try:
                client.update_pull_branch(kube_slug, pr_num)
                refreshed = client.get_pull(kube_slug, pr_num) if hasattr(client, "get_pull") else pr
                if isinstance(refreshed, Mapping) and refreshed.get("merged"):
                    return f"Auto-deploy PR #{pr_num} merged after branch update"
                head = refreshed.get("head") if isinstance(refreshed, Mapping) else pr.get("head")
                new_sha = str(head.get("sha") or "") if isinstance(head, Mapping) else ""
                if new_sha and hasattr(client, "merge_pull"):
                    if hasattr(client, "cancel_scheduled_merge"):
                        client.cancel_scheduled_merge(kube_slug, pr_num)
                    client.merge_pull(
                        kube_slug,
                        pr_num,
                        title=str((refreshed or pr).get("title") or title),
                        message=str((refreshed or pr).get("body") or body).rstrip("\n"),
                        head_commit_id=new_sha,
                        delete_branch_after_merge=False,
                        merge_when_checks_succeed=True,
                    )
                self.ledger.record_event(
                    "release_autodeploy_pr_updated",
                    {
                        "release_id": rel.release_id,
                        "stage_idx": rel.current_stage_idx,
                        "pr_number": pr_num,
                        "action": "updated_outdated_branch",
                        "head_sha": new_sha,
                    },
                    lane_id=rel.lane_id,
                )
                return f"Auto-deploy PR #{pr_num} was outdated; updated branch and re-armed auto-merge"
            except Exception:
                return None

        age_s = _pr_age_seconds(pr)
        head = pr.get("head")
        head_sha = str(head.get("sha") or "") if isinstance(head, Mapping) else ""
        if (
            age_s is not None
            and age_s >= DEFAULT_AUTODEPLOY_PR_REARM_AFTER
            and head_sha
            and hasattr(client, "get_commit_status")
            and hasattr(client, "merge_pull")
        ):
            try:
                st = client.get_commit_status(kube_slug, head_sha) or {}
                if str(st.get("state") or "").lower() == "success":
                    if hasattr(client, "cancel_scheduled_merge"):
                        client.cancel_scheduled_merge(kube_slug, pr_num)
                    client.merge_pull(
                        kube_slug,
                        pr_num,
                        title=title,
                        message=body,
                        head_commit_id=head_sha,
                        delete_branch_after_merge=False,
                        merge_when_checks_succeed=True,
                    )
                    self.ledger.record_event(
                        "release_autodeploy_pr_updated",
                        {
                            "release_id": rel.release_id,
                            "stage_idx": rel.current_stage_idx,
                            "pr_number": pr_num,
                            "action": "rearmed_green_pr",
                            "head_sha": head_sha,
                        },
                        lane_id=rel.lane_id,
                    )
                    return f"Auto-deploy PR #{pr_num} was green and unmerged; re-armed auto-merge"
            except Exception:
                return None
        return None

    def _tick_watching_autodeploy(self, rel: ReleaseRecord) -> ReleaseRecord:
        stage = rel.current_stage
        if stage is None:
            return self._enter_stage(rel, len(rel.stages))

        elapsed = self._stage_elapsed_seconds(rel, ("release_stage_entered", "release_recheck"))
        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        kube_repo = target.kube_repo
        overlay = str(stage.get("overlay") or "")
        images = [str(i) for i in (stage.get("images") or [])]
        tag = stage_image_tag(rel, stage)
        marker_patterns = []
        for img in images:
            short = _image_short_name(img)
            marker_patterns.append(
                re.compile(
                    rf"auto-deploy:\s+{re.escape(overlay)}\s+(?:[^\s=]*/)?{re.escape(short)}={re.escape(tag)}(?=\s|$)"
                )
            )
            if img != short:
                marker_patterns.append(
                    re.compile(
                        rf"auto-deploy:\s+{re.escape(overlay)}\s+{re.escape(img)}={re.escape(tag)}(?=\s|$)"
                    )
                )

        try:
            api_base, kube_slug = self._resolve_repo_api(kube_repo)
            client = self._get_client(api_base)
            closed_prs = client.list_pulls(kube_slug, state="closed", limit=30)
            open_prs = client.list_pulls(kube_slug, state="open", limit=30)
        except Exception as exc:
            if elapsed > self.autodeploy_timeout:
                summary = (
                    f"Auto-deploy poll failed past {int(self.autodeploy_timeout // 60)}m "
                    f"for {overlay} ({tag}): {str(exc)[:120]}"
                )
                rel = self.ledger.update_release(
                    rel.release_id,
                    status="deploy_failed",
                    error_summary=summary,
                )
                return self._notify_once(
                    rel,
                    f"autodeploy_timeout:{rel.current_stage_idx}:{tag}",
                    f"Auto-deploy stalled: {rel.repo_name} {tag}",
                    summary,
                    sound="request",
                )
            return self.ledger.update_release(
                rel.release_id,
                rollout_detail=f"Auto-deploy poll retry: {str(exc)[:120]}",
            )

        def _matches(pr: Mapping[str, Any]) -> bool:
            body = str(pr.get("body") or "")
            title = str(pr.get("title") or "")
            hay = f"{title}\n{body}"
            return any(pat.search(hay) for pat in marker_patterns)

        for pr in closed_prs:
            if pr.get("merged") and _matches(pr):
                merge_sha = str(pr.get("merge_commit_sha") or "")
                pr_num = int(pr["number"])
                pr_url = str(pr.get("html_url") or "")
                prev_pins = read_overlay_pins(kube_repo, overlay, images)
                return self._start_verifying_rollout(
                    rel,
                    kube_merge_sha=merge_sha,
                    rollout_detail=f"Auto-deploy PR #{pr_num} merged ({merge_sha[:10]}); verifying Flux rollout",
                    kube_pr_number=pr_num,
                    kube_pr_url=pr_url,
                    previous_pins=prev_pins,
                )

        matched_open_pr: Mapping[str, Any] | None = None
        for pr in open_prs:
            if _matches(pr):
                matched_open_pr = pr
                break

        if matched_open_pr is not None:
            pr_num = int(matched_open_pr["number"])
            pr_url = str(matched_open_pr.get("html_url") or "")
            if elapsed <= self.autodeploy_timeout:
                unstick_note = self._try_unstick_autodeploy_pr(rel, stage, client, kube_slug, matched_open_pr)
                return self.ledger.update_release(
                    rel.release_id,
                    kube_pr_number=pr_num,
                    kube_pr_url=pr_url,
                    rollout_detail=unstick_note or f"Auto-deploy PR #{pr_num} open; waiting for merge",
                )
            rel = self.ledger.update_release(
                rel.release_id,
                kube_pr_number=pr_num,
                kube_pr_url=pr_url,
            )

        kustomize_text, pin_sha = _read_overlay_kustomization(kube_repo, overlay, fetch_origin=True)
        if _overlay_pins_match_tag(kustomize_text, images, tag) and pin_sha:
            prev_pins = read_overlay_pins(kube_repo, overlay, images)
            return self._start_verifying_rollout(
                rel,
                kube_merge_sha=pin_sha,
                rollout_detail=f"Overlay already pinned at {tag} ({pin_sha[:10]}); verifying Flux rollout",
                previous_pins=prev_pins,
            )

        if elapsed > self.autodeploy_timeout:
            pr_ref = f" (PR #{rel.kube_pr_number})" if rel.kube_pr_number else ""
            summary = f"Auto-deploy PR{pr_ref} for {overlay} ({tag}) not merged within {int(self.autodeploy_timeout // 60)}m"
            rel = self.ledger.update_release(
                rel.release_id,
                status="deploy_failed",
                error_summary=summary,
            )
            return self._notify_once(
                rel,
                f"autodeploy_timeout:{rel.current_stage_idx}:{tag}",
                f"Auto-deploy stalled: {rel.repo_name} {tag}",
                summary,
                sound="request",
            )
        return rel

    def _tick_deploying(self, rel: ReleaseRecord) -> ReleaseRecord:
        log_path = Path(rel.deploy_log_path) if rel.deploy_log_path else None
        exit_path = Path(str(log_path) + ".exit") if log_path else None
        exit_code: int | None = None
        if exit_path and exit_path.is_file():
            try:
                raw = exit_path.read_text(encoding="utf-8").strip()
                if raw:
                    exit_code = int(raw.splitlines()[-1])
            except (OSError, ValueError):
                exit_code = None

        if (
            rel.deploy_pid is None
            and exit_code is None
            and (rel.rollout_detail or "").startswith(QUEUED_DETAIL_PREFIX)
        ):
            if self._has_other_running_deploy(rel.release_id):
                q_elapsed = self._stage_elapsed_seconds(
                    rel, ("release_deploy_queued", "release_stage_entered", "release_recheck")
                )
                if q_elapsed > self.deploying_queue_timeout:
                    summary = (
                        f"Queued bump-image.sh timed out after {int(self.deploying_queue_timeout // 60)}m "
                        "waiting for another deploy"
                    )
                    rel = self.ledger.update_release(
                        rel.release_id,
                        status="deploy_failed",
                        deploy_pid=None,
                        deploy_boot_id=None,
                        error_summary=summary,
                    )
                    return self._notify_once(
                        rel,
                        f"deploy_queue_timeout:{rel.current_stage_idx}",
                        f"Deploy queue timed out: {rel.repo_name}",
                        summary,
                        sound="request",
                    )
                return rel
            stage = rel.current_stage
            target = resolve_deploy_target(
                rel.repo_name,
                config_path=self.config_path,
                kube_repo_override=self.kube_repo_override,
            )
            if stage is not None and rel.tag:
                overlay = str(stage.get("overlay") or "")
                stage_tag = stage_image_tag(rel, stage) or rel.tag
                if log_path is None:
                    log_path = self._state_logs_dir() / f"{rel.release_id}-stage{rel.current_stage_idx}.log"
                    exit_path = Path(str(log_path) + ".exit")
                if self._deploy_launcher is not None:
                    pid: int | None = self._deploy_launcher(rel, stage, target.kube_repo, log_path)
                else:
                    pid = self._spawn_bump_script(rel, stage, target.kube_repo, log_path, exit_path)
                if pid is not None:
                    rel = self.ledger.update_release(
                        rel.release_id,
                        deploy_pid=pid,
                        deploy_boot_id=read_boot_id(),
                        deploy_log_path=str(log_path),
                        rollout_detail=f"Running bump-image.sh for {overlay} ({stage_tag})",
                    )
                    self.ledger.record_event(
                        "release_deploy_started",
                        {
                            "release_id": rel.release_id,
                            "stage": stage.get("name"),
                            "overlay": overlay,
                            "tag": stage_tag,
                            "pid": pid,
                            "log_path": str(log_path),
                        },
                        lane_id=rel.lane_id,
                    )
                    return rel

        cur_boot = read_boot_id()
        stale_boot_pid = bool(rel.deploy_boot_id and cur_boot and rel.deploy_boot_id != cur_boot)

        if exit_code is None and not stale_boot_pid and _pid_alive(
            rel.deploy_pid,
            boot_id=rel.deploy_boot_id,
            current_boot_id=cur_boot,
        ):
            d_elapsed = self._stage_elapsed_seconds(
                rel, ("release_deploy_started", "release_stage_entered", "release_recheck")
            )
            if d_elapsed > self.deploying_timeout:
                stuck_pid = rel.deploy_pid
                if not self.dry_run:
                    _terminate_deploy_pid(stuck_pid)
                summary = (
                    f"bump-image.sh timed out after {int(self.deploying_timeout // 60)}m "
                    f"(pid {stuck_pid}, log: {log_path})"
                )
                rel = self.ledger.update_release(
                    rel.release_id,
                    status="deploy_failed",
                    deploy_pid=None,
                    deploy_boot_id=None,
                    error_summary=summary,
                )
                return self._notify_once(
                    rel,
                    f"deploy_timeout:{rel.current_stage_idx}",
                    f"Deploy timed out: {rel.repo_name}",
                    summary,
                    sound="request",
                )
            return rel

        if exit_code is None and (not log_path or not log_path.is_file() or log_path.stat().st_size == 0):
            if stale_boot_pid:
                summary = (
                    f"Host reboot interrupted bump-image.sh before writing exit status or output "
                    f"(stale pid {rel.deploy_pid} from boot {rel.deploy_boot_id}, log: {log_path})"
                )
                notify_key = f"deploy_reboot_stale:{rel.current_stage_idx}"
                notify_title = f"Deploy interrupted by reboot: {rel.repo_name}"
            else:
                summary = f"bump-image.sh terminated before writing exit status or output (log: {log_path})"
                notify_key = f"deploy_terminated:{rel.current_stage_idx}"
                notify_title = f"Deploy terminated: {rel.repo_name}"
            rel = self.ledger.update_release(
                rel.release_id,
                status="deploy_failed",
                deploy_pid=None,
                deploy_boot_id=None,
                error_summary=summary,
            )
            return self._notify_once(
                rel,
                notify_key,
                notify_title,
                summary,
                sound="request",
            )

        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        pr_num, pr_url, merge_sha = (
            _parse_bump_log(log_path, target.kube_repo) if log_path else (None, None, None)
        )

        if exit_code is not None and exit_code != 0:
            tail = ""
            if log_path and log_path.is_file():
                lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                tail = lines[-1][:180] if lines else ""
            summary = f"bump-image.sh exited {exit_code}: {tail}" if tail else f"bump-image.sh exited {exit_code}"
            rel = self.ledger.update_release(
                rel.release_id,
                status="deploy_failed",
                deploy_pid=None,
                deploy_boot_id=None,
                kube_pr_number=pr_num or rel.kube_pr_number,
                kube_pr_url=pr_url or rel.kube_pr_url,
                error_summary=summary,
            )
            return self._notify_once(
                rel,
                f"deploy_failed:{rel.current_stage_idx}:{exit_code}",
                f"Deploy failed: {rel.repo_name} {rel.tag or ''}".strip(),
                f"{summary} (log: {log_path})",
                sound="request",
            )

        if not merge_sha:
            # Check if bump-image exited 0 with "nothing to change" (already pinned).
            if log_path and log_path.is_file():
                txt = log_path.read_text(encoding="utf-8", errors="replace").lower()
                if "nothing to change" in txt or "already at" in txt:
                    return self._enter_stage(
                        self.ledger.update_release(
                            rel.release_id,
                            deploy_pid=None,
                            deploy_boot_id=None,
                            rollout_detail=f"Overlay already pinned at {rel.tag}",
                        ),
                        rel.current_stage_idx + 1,
                    )
            if stale_boot_pid and exit_code is None:
                summary = (
                    f"Host reboot interrupted bump-image.sh (stale pid {rel.deploy_pid} "
                    f"from boot {rel.deploy_boot_id}; no merge SHA in log: {log_path})"
                )
                notify_key = f"deploy_reboot_stale:{rel.current_stage_idx}"
                notify_title = f"Deploy interrupted by reboot: {rel.repo_name}"
            else:
                summary = f"bump-image.sh finished without merge SHA (log: {log_path})"
                notify_key = f"deploy_no_sha:{rel.current_stage_idx}"
                notify_title = f"Deploy incomplete: {rel.repo_name}"
            rel = self.ledger.update_release(
                rel.release_id,
                status="deploy_failed",
                deploy_pid=None,
                deploy_boot_id=None,
                kube_pr_number=pr_num or rel.kube_pr_number,
                kube_pr_url=pr_url or rel.kube_pr_url,
                error_summary=summary,
            )
            return self._notify_once(
                rel,
                notify_key,
                notify_title,
                summary,
                sound="request",
            )

        return self._start_verifying_rollout(
            rel,
            kube_merge_sha=merge_sha,
            rollout_detail=f"kube-lvl47 PR #{pr_num or '?'} merged ({merge_sha[:10]}); verifying Flux & workloads",
            deploy_pid=None,
            deploy_boot_id=None,
            kube_pr_number=pr_num or rel.kube_pr_number,
            kube_pr_url=pr_url or rel.kube_pr_url,
        )

    def _tick_verifying_rollout(self, rel: ReleaseRecord) -> ReleaseRecord:
        stage = rel.current_stage
        if stage is None:
            return self._enter_stage(rel, len(rel.stages))

        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        res = verify_stage_rollout(
            stage,
            kube_merge_sha=rel.kube_merge_sha or "",
            kube_repo=target.kube_repo,
            kubectl_runner=self._kubectl_runner,
        )
        if res.state == "ready":
            rel = self.ledger.update_release(rel.release_id, rollout_detail=res.detail, error_summary=None)
            return self._enter_stage(rel, rel.current_stage_idx + 1)

        if res.state == "failed":
            rollback_hint = f" | Rollback: {rel.rollback_cmd}" if rel.rollback_cmd else ""
            rel = self.ledger.update_release(
                rel.release_id,
                status="rollout_failed",
                rollout_detail=res.detail,
                error_summary=res.detail,
            )
            return self._notify_once(
                rel,
                f"rollout_failed:{rel.current_stage_idx}:{res.detail[:60]}",
                f"Rollout FAILED: {rel.repo_name} {rel.tag or ''}".strip(),
                f"{res.detail}{rollback_hint}",
                sound="request",
            )

        rel, elapsed = self._rollout_elapsed_seconds(rel)
        if elapsed > self.rollout_timeout:
            summary = f"Rollout timed out after {int(self.rollout_timeout // 60)}m: {res.detail}"
            rollback_hint = f" | Rollback: {rel.rollback_cmd}" if rel.rollback_cmd else ""
            rel = self.ledger.update_release(
                rel.release_id,
                status="rollout_failed",
                rollout_detail=res.detail,
                error_summary=summary,
            )
            return self._notify_once(
                rel,
                f"rollout_timeout:{rel.current_stage_idx}",
                f"Rollout timed out: {rel.repo_name} {rel.tag or ''}".strip(),
                f"{summary}{rollback_hint}",
                sound="request",
            )

        if rel.rollout_detail != res.detail:
            return self.ledger.update_release(rel.release_id, rollout_detail=res.detail)
        return rel

    def _tick_await_deploy_approval(
        self,
        rel: ReleaseRecord,
        *,
        fetched_kube_repos: set[Path] | None = None,
    ) -> ReleaseRecord:
        stage = rel.current_stage
        if stage is None or not (rel.tag or "").strip():
            return rel
        overlay = str(stage.get("overlay") or "").strip()
        images = [str(i) for i in (stage.get("images") or []) if str(i).strip()]
        if not overlay or not images:
            return rel
        if self.dry_run and self._kubectl_runner is None and self._deploy_launcher is None:
            return rel

        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        kube_repo = target.kube_repo
        do_fetch = fetched_kube_repos is None or kube_repo not in fetched_kube_repos
        if fetched_kube_repos is not None:
            fetched_kube_repos.add(kube_repo)
        stage_tag = stage_image_tag(rel, stage)
        kustomize_text, pin_sha = _read_overlay_kustomization(kube_repo, overlay, fetch_origin=do_fetch)
        newer_pinned = _overlay_pins_newer_than_tag(kustomize_text, images, stage_tag)
        if newer_pinned:
            detail = f"Superseded: overlay already pinned at newer tag {newer_pinned}"
            skipped = self.ledger.update_release(
                rel.release_id,
                status="skipped",
                rollout_detail=detail,
                completed_at=time.time(),
                error_summary=None,
            )
            self.ledger.record_event(
                "release_superseded",
                {
                    "release_id": rel.release_id,
                    "superseded_by": f"overlay:{newer_pinned}",
                    "commit_sha": rel.commit_sha,
                    "pinned_tag": newer_pinned,
                },
                lane_id=rel.lane_id,
            )
            return skipped
        if not _overlay_pins_match_tag(kustomize_text, images, stage_tag):
            cfg = self._get_releases_config()
            eligible, auto_reason = should_auto_deploy_stage(rel, stage, cfg)
            if eligible and not (self.dry_run and self._deploy_launcher is None):
                return self._auto_trigger_deploy(rel, stage, reason=auto_reason)
            updated_rel = self._maybe_auto_retry_deploy_failed(rel, stage=stage, kube_repo=kube_repo, overlay=overlay)
            if updated_rel.status == "await_deploy_approval" and cfg.approval_reminder_seconds > 0:
                elapsed = self._stage_elapsed_seconds(updated_rel, ("release_stage_entered", "release_recheck"))
                if elapsed >= cfg.approval_reminder_seconds:
                    tag_or_sha = updated_rel.tag or updated_rel.commit_sha[:8]
                    stall_key = f"{APPROVAL_STALL_NOTIFY_PREFIX}{updated_rel.current_stage_idx}:{tag_or_sha}"
                    if updated_rel.last_notified_key != stall_key:
                        self.ledger.record_event(
                            "release_approval_stalled",
                            {
                                "release_id": updated_rel.release_id,
                                "stage_idx": updated_rel.current_stage_idx,
                                "stage": stage.get("name"),
                                "elapsed_s": round(elapsed, 1),
                                "reason": auto_reason,
                                "stage_hold": bool(stage.get("hold")),
                            },
                            lane_id=updated_rel.lane_id,
                        )
                        wait_str = f"{int(elapsed // 60)}m" if elapsed >= 60 else f"{int(elapsed)}s"
                        reasons: list[str] = []
                        if stage.get("hold"):
                            reasons.append("stage_on_hold")
                        if updated_rel.risk_flags:
                            reasons.append(f"high_risk_flags:{','.join(updated_rel.risk_flags)}")
                        if auto_reason and auto_reason not in reasons:
                            reasons.append(auto_reason)
                        reason_txt = ", ".join(reasons) if reasons else "awaiting approval"
                        return self._notify_once(
                            updated_rel,
                            stall_key,
                            title=f"Deploy still awaiting approval: {updated_rel.repo_name} {tag_or_sha}",
                            body=(
                                f"Waiting {wait_str} on {stage.get('name')} ({reason_txt}). "
                                f"Run: factory-ctl release deploy {updated_rel.release_id} or press Ctrl+A r"
                            ),
                            sound="request",
                            space_name="factory-deployments",
                        )
            return updated_rel

        res = verify_stage_rollout(
            stage,
            kube_merge_sha=pin_sha or (rel.kube_merge_sha or ""),
            kube_repo=kube_repo,
            kubectl_runner=self._kubectl_runner,
        )
        if res.state == "ready":
            updated = self.ledger.update_release(
                rel.release_id,
                kube_merge_sha=pin_sha or rel.kube_merge_sha,
                rollout_detail=f"Overlay already pinned at {rel.tag}; {res.detail}",
            )
            return self._enter_stage(updated, rel.current_stage_idx + 1)
        if res.state == "pending" and pin_sha:
            return self._start_verifying_rollout(
                rel,
                kube_merge_sha=pin_sha,
                rollout_detail=f"Overlay already pinned at {rel.tag} ({pin_sha[:10]}); verifying Flux & workloads",
            )
        return rel

    def _tick_deploy_failed(
        self,
        rel: ReleaseRecord,
        *,
        fetched_kube_repos: set[Path] | None = None,
    ) -> ReleaseRecord:
        stage = rel.current_stage
        if stage is None or not (rel.tag or "").strip():
            return rel
        if self.dry_run and self._kubectl_runner is None and self._deploy_launcher is None:
            return rel
        age_s = time.time() - float(rel.updated_at or rel.created_at or 0.0)
        if age_s > 86_400.0:
            return rel
        overlay = str(stage.get("overlay") or "").strip()
        images = [str(i) for i in (stage.get("images") or []) if str(i).strip()]
        if not overlay or not images:
            return rel

        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        kube_repo = target.kube_repo
        do_fetch = fetched_kube_repos is None or kube_repo not in fetched_kube_repos
        if fetched_kube_repos is not None:
            fetched_kube_repos.add(kube_repo)
        stage_tag = stage_image_tag(rel, stage)
        kustomize_text, pin_sha = _read_overlay_kustomization(kube_repo, overlay, fetch_origin=do_fetch)
        newer_pinned = _overlay_pins_newer_than_tag(kustomize_text, images, stage_tag)
        if newer_pinned:
            detail = f"Superseded: overlay already pinned at newer tag {newer_pinned}"
            skipped = self.ledger.update_release(
                rel.release_id,
                status="skipped",
                rollout_detail=detail,
                completed_at=time.time(),
                error_summary=None,
            )
            self.ledger.record_event(
                "release_superseded",
                {
                    "release_id": rel.release_id,
                    "superseded_by": f"overlay:{newer_pinned}",
                    "commit_sha": rel.commit_sha,
                    "pinned_tag": newer_pinned,
                },
                lane_id=rel.lane_id,
            )
            return skipped
        if not _overlay_pins_match_tag(kustomize_text, images, stage_tag):
            eligible, auto_reason = should_auto_deploy_stage(rel, stage, self._get_releases_config())
            if eligible and not (self.dry_run and self._deploy_launcher is None):
                return self._auto_trigger_deploy(rel, stage, reason=auto_reason)
            return self._maybe_auto_retry_deploy_failed(rel, stage=stage, kube_repo=kube_repo, overlay=overlay)

        res = verify_stage_rollout(
            stage,
            kube_merge_sha=pin_sha or (rel.kube_merge_sha or ""),
            kube_repo=kube_repo,
            kubectl_runner=self._kubectl_runner,
        )
        self.ledger.record_event(
            "release_deploy_recovered",
            {
                "release_id": rel.release_id,
                "stage_idx": rel.current_stage_idx,
                "kube_merge_sha": pin_sha or rel.kube_merge_sha or "",
                "rollout_state": res.state,
                "detail": res.detail,
            },
            lane_id=rel.lane_id,
        )
        if res.state == "ready":
            updated = self.ledger.update_release(
                rel.release_id,
                kube_merge_sha=pin_sha or rel.kube_merge_sha,
                rollout_detail=f"Auto-recovered deploy (overlay pinned at {rel.tag}); {res.detail}",
                error_summary=None,
            )
            return self._enter_stage(updated, rel.current_stage_idx + 1)
        return self._start_verifying_rollout(
            rel,
            kube_merge_sha=pin_sha or rel.kube_merge_sha,
            rollout_detail=f"Auto-recovered deploy (overlay pinned at {rel.tag}); verifying Flux & workloads",
            error_summary=None,
        )

    def _stage_deploy_authorized(self, rel: ReleaseRecord, stage: Mapping[str, Any], overlay: str) -> bool:
        if rel.deploy_mode in ("auto_watch", "auto_factory") or bool(stage.get("auto_deploy")):
            return True
        stage_name = str(stage.get("name") or "")
        for ev in self.ledger.list_events(kind="release_deploy_started", limit=60):
            p = ev.payload or {}
            if p.get("release_id") != rel.release_id:
                continue
            if (
                p.get("stage_idx") == rel.current_stage_idx
                or (stage_name and p.get("stage") == stage_name)
                or (overlay and p.get("overlay") == overlay)
            ):
                return True
        return False

    def _count_stage_auto_retries(self, rel: ReleaseRecord) -> int:
        count = 0
        for ev in self.ledger.list_events(kind="release_deploy_auto_retry", limit=60):
            p = ev.payload or {}
            if p.get("release_id") == rel.release_id and int(p.get("stage_idx", -1)) == rel.current_stage_idx:
                count += 1
        return count

    def _cleanup_stale_bump_branch_and_worktree(
        self,
        kube_repo: Path,
        *,
        branch: str = "",
        worktree: Path | None = None,
    ) -> dict[str, Any]:
        cleaned: dict[str, Any] = {"branch": branch, "worktree": str(worktree) if worktree else ""}
        if not branch.startswith("feature/bump-"):
            return cleaned
        wt = worktree
        if wt is None:
            cand_wt = (kube_repo.resolve() / ".claude" / "worktrees" / branch.removeprefix("feature/")).resolve()
            if cand_wt.is_dir():
                wt = cand_wt
                cleaned["worktree"] = str(wt)
        if not self.dry_run and self._deploy_launcher is None:
            try:
                api_base, slug = self._resolve_repo_api(kube_repo)
                client = self._get_client(api_base)
                open_prs = client.list_pulls(slug, state="open", limit=50)
                if isinstance(open_prs, list):
                    for pr in open_prs:
                        head = pr.get("head") if isinstance(pr, Mapping) else None
                        if isinstance(head, Mapping) and str(head.get("ref") or "") == branch:
                            client.request("PATCH", f"/repos/{slug}/pulls/{int(pr['number'])}", {"state": "closed"})
                            cleaned["closed_pr"] = int(pr["number"])
                try:
                    client.request("DELETE", f"/repos/{slug}/branches/{urllib.parse.quote(branch, safe='/')}")
                    cleaned["deleted_remote_branch"] = True
                except Exception:
                    _git(kube_repo, "push", "origin", "--delete", branch)
            except Exception:
                pass
            if wt is not None and wt.is_dir():
                _git(kube_repo, "worktree", "remove", "--force", str(wt))
                cleaned["removed_worktree"] = True
            _git(kube_repo, "branch", "-D", branch)
        return cleaned

    def _maybe_auto_retry_deploy_failed(
        self,
        rel: ReleaseRecord,
        *,
        stage: Mapping[str, Any],
        kube_repo: Path,
        overlay: str,
    ) -> ReleaseRecord:
        if not self._stage_deploy_authorized(rel, stage, overlay):
            return rel
        log_tail = ""
        log_path = Path(rel.deploy_log_path) if rel.deploy_log_path else None
        if log_path is not None and log_path.is_file():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                log_tail = "\n".join(lines[-60:])
            except OSError:
                log_tail = ""

        is_transient, reason = classify_deploy_failure_transient(rel.error_summary, log_tail)
        prior_retries = self._count_stage_auto_retries(rel)
        if not is_transient or prior_retries >= MAX_DEPLOY_AUTO_RETRIES:
            esc_key = f"{DEPLOY_FAILED_ESCALATED_PREFIX}{rel.current_stage_idx}:{reason}"
            return self._notify_once(
                rel,
                esc_key,
                f"Deploy needs decision: {rel.repo_name} {rel.tag or ''}".strip(),
                f"{rel.error_summary or reason} (auto-retries: {prior_retries}/{MAX_DEPLOY_AUTO_RETRIES})",
                sound="request",
            )

        if self._has_other_running_deploy(rel.release_id):
            return rel
        since_fail = time.time() - float(rel.updated_at or 0.0)
        if since_fail < DEPLOY_AUTO_RETRY_COOLDOWN_S:
            return rel

        attempt = prior_retries + 1
        out_log = self._state_logs_dir() / f"{rel.release_id}-stage{rel.current_stage_idx}-retry{attempt}.log"
        out_exit = Path(str(out_log) + ".exit")
        worktree = extract_resumable_ship_worktree(rel.error_summary, log_tail, kube_repo=kube_repo)
        bump_branch = extract_bump_branch_name(rel.error_summary, log_tail, worktree=worktree)
        cleaned: dict[str, Any] = {}
        if bump_branch:
            cleaned = self._cleanup_stale_bump_branch_and_worktree(kube_repo, branch=bump_branch, worktree=worktree)
        mode = "fresh_bump_after_cleanup" if bump_branch else "retry_bump"
        detail = f"Auto-retrying bump-image.sh ({attempt}/{MAX_DEPLOY_AUTO_RETRIES}, {reason}) for {overlay} ({rel.tag})"
        if self._deploy_launcher is not None:
            pid: int | None = self._deploy_launcher(rel, stage, kube_repo, out_log)
        else:
            pid = self._spawn_bump_script(rel, stage, kube_repo, out_log, out_exit)

        if pid is None:
            return rel

        self.ledger.record_event(
            "release_deploy_auto_retry",
            {
                "release_id": rel.release_id,
                "stage_idx": rel.current_stage_idx,
                "stage": stage.get("name"),
                "overlay": overlay,
                "tag": rel.tag,
                "attempt": attempt,
                "mode": mode,
                "reason": reason,
                "bump_branch": bump_branch,
                "cleaned": cleaned,
                "pid": pid,
                "log_path": str(out_log),
            },
            lane_id=rel.lane_id,
        )
        return self.ledger.update_release(
            rel.release_id,
            status="deploying",
            deploy_pid=pid,
            deploy_boot_id=read_boot_id(),
            deploy_log_path=str(out_log),
            error_summary=None,
            rollout_detail=detail,
        )

    def _tick_rollout_failed(self, rel: ReleaseRecord) -> ReleaseRecord:
        stage = rel.current_stage
        if stage is None:
            return rel
        if self.dry_run and self._kubectl_runner is None and self._deploy_launcher is None:
            return rel
        age_s = time.time() - float(rel.updated_at or rel.created_at or 0.0)
        if age_s > 86_400.0:
            return rel
        target = resolve_deploy_target(
            rel.repo_name,
            config_path=self.config_path,
            kube_repo_override=self.kube_repo_override,
        )
        res = verify_stage_rollout(
            stage,
            kube_merge_sha=rel.kube_merge_sha or "",
            kube_repo=target.kube_repo,
            kubectl_runner=self._kubectl_runner,
        )
        if res.state == "ready":
            self.ledger.record_event(
                "release_rollout_recovered",
                {
                    "release_id": rel.release_id,
                    "stage_idx": rel.current_stage_idx,
                    "detail": res.detail,
                },
                lane_id=rel.lane_id,
            )
            rel = self.ledger.update_release(
                rel.release_id,
                rollout_detail=f"Auto-recovered: {res.detail}",
                error_summary=None,
            )
            return self._enter_stage(rel, rel.current_stage_idx + 1)
        return rel

    def _supersede_ci_failed_releases(
        self,
        active: Sequence[ReleaseRecord],
        all_releases: Sequence[ReleaseRecord],
    ) -> list[ReleaseRecord]:
        green_statuses = {
            "ci_green",
            "await_deploy_approval",
            "watching_autodeploy",
            "deploying",
            "verifying_rollout",
            "deployed",
        }
        updated: list[ReleaseRecord] = []
        for rel in active:
            if rel.status not in ("ci_failed", "deploy_failed", "await_deploy_approval", "watching_autodeploy", "rollout_failed"):
                continue
            eligible_superseder_statuses = (
                {"deployed"}
                if rel.status in ("deploy_failed", "watching_autodeploy")
                else green_statuses
            )
            repo_root = Path(rel.repo_root) if rel.repo_root else Path("")
            base_branch = (rel.base_branch or "main").strip() or "main"
            superseder: ReleaseRecord | None = None
            for cand in all_releases:
                if cand.release_id == rel.release_id:
                    continue
                if cand.repo_name != rel.repo_name:
                    continue
                if ((cand.base_branch or "main").strip() or "main") != base_branch:
                    continue
                if cand.created_at <= rel.created_at:
                    continue
                if rel.status in ("deploy_failed", "watching_autodeploy"):
                    if cand.status not in eligible_superseder_statuses:
                        continue
                elif cand.status not in eligible_superseder_statuses and cand.ci_state != "success":
                    continue
                if (
                    rel.repo_root
                    and repo_root.is_dir()
                    and _git_commit_exists(repo_root, rel.commit_sha)
                    and _git_commit_exists(repo_root, cand.commit_sha)
                    and not _is_ancestor_in_repo(repo_root, rel.commit_sha, cand.commit_sha)
                ):
                    continue
                if superseder is None or cand.created_at > superseder.created_at:
                    superseder = cand
            if superseder is None:
                continue
            detail = f"Superseded by newer green release {superseder.release_id} ({superseder.commit_sha[:8]})"
            skipped = self.ledger.update_release(
                rel.release_id,
                status="skipped",
                rollout_detail=detail,
                completed_at=time.time(),
                error_summary=None,
            )
            self.ledger.record_event(
                "release_superseded",
                {
                    "release_id": rel.release_id,
                    "superseded_by": superseder.release_id,
                    "commit_sha": rel.commit_sha,
                    "newer_sha": superseder.commit_sha,
                },
                lane_id=rel.lane_id,
            )
            dkey = f"{rel.repo_name}:release-ci_failed-{rel.commit_sha[:12]}"
            self.ledger.resolve_proactive_proposals(
                dedupe_key=dkey,
                status="triaged",
                verdict="stale",
                reason=detail,
            )
            self.ledger.resolve_alerts(dedupe_key=dkey, resolved_by="release_superseded")
            updated.append(skipped)
        return updated

    def tick_release(
        self,
        rel: ReleaseRecord,
        *,
        fetched_kube_repos: set[Path] | None = None,
    ) -> ReleaseRecord:
        if rel.status == "post_merge_ci":
            return self._tick_post_merge_ci(rel)
        if rel.status == "await_deploy_approval":
            return self._tick_await_deploy_approval(rel, fetched_kube_repos=fetched_kube_repos)
        if rel.status == "watching_autodeploy":
            return self._tick_watching_autodeploy(rel)
        if rel.status == "deploying":
            return self._tick_deploying(rel)
        if rel.status == "verifying_rollout":
            return self._tick_verifying_rollout(rel)
        if rel.status == "deploy_failed":
            return self._tick_deploy_failed(rel, fetched_kube_repos=fetched_kube_repos)
        if rel.status == "rollout_failed":
            return self._tick_rollout_failed(rel)
        return rel

    def tick_all(self, *, force: bool = False) -> list[ReleaseRecord]:
        if self.dry_run and self._client_factory is None and self._kubectl_runner is None and self._deploy_launcher is None:
            return []
        active = self.ledger.list_releases(active_only=True)
        has_queued_deploy = any(
            rel.status == "deploying"
            and rel.deploy_pid is None
            and (rel.rollout_detail or "").startswith(QUEUED_DETAIL_PREFIX)
            for rel in active
        )
        now_mono = time.monotonic()
        if not force and not has_queued_deploy and self._last_tick_mono and (now_mono - self._last_tick_mono) < self.poll_interval:
            return []
        self._last_tick_mono = now_mono
        updated: list[ReleaseRecord] = []
        pre_superseded = self._supersede_ci_failed_releases(
            active,
            self.ledger.list_releases(active_only=False, limit=100),
        )
        if pre_superseded:
            updated.extend(pre_superseded)
            active = self.ledger.list_releases(active_only=True)
        fetched_kube_repos: set[Path] = set()
        for rel in active:
            if rel.status in (
                "post_merge_ci",
                "await_deploy_approval",
                "watching_autodeploy",
                "deploying",
                "verifying_rollout",
                "deploy_failed",
                "rollout_failed",
            ):
                updated.append(self.tick_release(rel, fetched_kube_repos=fetched_kube_repos))
        refreshed_active = self.ledger.list_releases(active_only=True)
        all_releases = self.ledger.list_releases(active_only=False, limit=100)
        updated.extend(self._supersede_ci_failed_releases(refreshed_active, all_releases))
        return updated


def render_releases_board(releases: list[ReleaseRecord], *, width: int | None = None) -> str:
    """Render a compact text table of tracked releases for CLI output."""
    header = "=== FACTORY RELEASES ==="
    rel_col_w = (
        max(24, min(42, max((len(r.release_id) for r in releases), default=24)))
        if (width is None or width >= 110)
        else 24
    )
    col_hdr = f"{'RELEASE':<{rel_col_w}} {'REPO':<16} {'TAG/SHA':<14} {'STATUS':<22} {'STAGE':<14} DETAIL"
    div_w = min(width, 118 + (rel_col_w - 24)) if width else (118 + (rel_col_w - 24))
    div = "-" * div_w
    lines = [header, "", col_hdr, div]
    if not releases:
        lines.append("(no tracked releases yet — run: factory-ctl release track <repo> [sha])")
        return "\n".join(lines)
    for rel in releases:
        tag_or_sha = rel.tag or rel.commit_sha[:10]
        st = rel.current_stage
        stage_str = (
            f"{st.get('name', '?')}({rel.current_stage_idx + 1}/{len(rel.stages)})"
            if st and rel.stages
            else "-"
        )
        detail = (rel.error_summary or rel.rollout_detail or "").replace("\r", " ").replace("\n", " ")
        prefixes: list[str] = []
        if rel.status == "await_deploy_approval":
            if bool((st or {}).get("hold")):
                prefixes.append("[hold]")
            if rel.risk_flags:
                prefixes.append(f"[risk: {','.join(rel.risk_flags)}]")
        if prefixes:
            detail = f"{' '.join(prefixes)} {detail}".strip()
        row = (
            f"{rel.release_id[:rel_col_w]:<{rel_col_w}} {rel.repo_name[:16]:<16} {tag_or_sha[:14]:<14} "
            f"{rel.status[:22]:<22} {stage_str[:14]:<14} {detail[:48]}"
        )
        lines.append(row[:width] if width else row)
    return "\n".join(lines)
