"""Core orchestration controller for the Workday Herdr Agent Factory."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
import zlib
from dataclasses import replace
from datetime import tzinfo
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .agy_watch import (
    AgyWatchConfig,
    AgyWatcher,
    load_agy_watch_config,
)
from .jev_watch import (
    JevWatchConfig,
    JevWatcher,
    load_jev_watch_config,
)
from .thinker_watch import (
    ThinkerWatchConfig,
    ThinkerWatcher,
    load_thinker_watch_config,
)
from .niche_researcher import (
    NicheResearcher,
    NicheResearcherConfig,
    load_niche_researcher_config,
)
from .dispatcher import (
    ACTIVE_DISPATCH_STATUSES,
    AutoDispatcher,
    DispatcherConfig,
    PAUSED_DISPATCH_STATUSES,
    load_dispatcher_config,
)
from .artifacts import (
    FACTORY_DIR_NAME,
    assess_honcho_closeout,
    clear_blocker,
    factory_dir,
    freeze_candidate,
    parse_review,
    preflight_candidate,
    read_json,
    resolve_and_validate_base_sha,
    run_adversarial_review,
    run_cleanup_audit,
    validate_feature_branch_name,
    write_json,
)
from .beads import (
    _extract_json,
    _extract_single_issue_dict,
    _run_bd_readonly,
    canonical_repo_name,
    collect_local_beads,
    create_bead,
    discover_local_bead_repos,
    format_epoch_timestamp,
    has_onboarded_beads,
    inspect_beads_python_hooks,
    is_missing_issue_error,
    parse_iso_timestamp,
)
from .capabilities import (
    HostCapabilities,
    HostResources,
    RepoCapability,
    check_repo_capability,
    has_honcho_api_key,
    has_honcho_plugin,
    has_remote_factory_branch,
    host_resources_from_capabilities,
    probe_agy_version,
    probe_host_capabilities,
    probe_host_resources,
)
from .dashboard import (
    describe_lane_status,
    filter_and_sort_lanes,
    is_lane_active,
    is_lane_slot_active,
    lane_pane_statuses,
    summarize_blocked_pane_output,
    summarize_lane_statuses,
)
from .experiments import assign_experiments, load_experiments_config, resolve_prompt_path
from .flash_bumps import try_flash_version_bump_fast_path
from .fleet import (
    DEFAULT_MAX_LANES,
    FleetConfig,
    RemoteHostSnapshot,
    collect_fleet_snapshots,
    format_agent_summary_line,
    load_fleet_config,
    qualify_machine_key,
    relay_ceo_packet_to_master,
    relay_wiki_delta_to_master,
    resolve_fleet_max_lanes,
    resolve_max_held_lanes,
    resolve_max_lanes,
    run_remote_factory_ctl,
    run_remote_factory_json,
    split_machine_key,
    summarize_fleet_agents,
    sync_fleet_beads,
    sync_master_fleet_config,
)
from .wiki_hub import (
    WikiValidationError,
    ensure_wiki_hub_synced,
    load_wiki_config,
    preflight_wiki_delta_markdown,
    process_next_wiki_delta,
    validate_wiki_delta,
)

DEFAULT_PREREQ_PARK_SECONDS = 300.0
DEFAULT_PREREQ_SNOOZE_HOURS = 6.0
DEFAULT_NEEDS_CEO_RETRY_BASE_SECONDS = 300.0
DEFAULT_NEEDS_CEO_MAX_RETRIES = 3
DEFAULT_NEEDS_CEO_RETRY_MAX_BACKOFF_SECONDS = 1800.0
DEFAULT_CEO_WAKE_PENDING_RETRY_SECONDS = 30.0
DEFAULT_LOCAL_ONLY_CLOSE_BEAD_GRACE_SECONDS = 120.0
STARTUP_RECOVERY_MAX_ATTEMPTS = 3
STARTUP_RECOVERY_COOLDOWN_SECONDS = 30.0
STARTUP_AUTO_MODE_GRACE_SECONDS = 10.0
STARTUP_AUTO_MODE_MAX_RESTARTS = 2
STARTUP_MODEL_FAILURE_GRACE_SECONDS = 5.0
STARTUP_BOOTSTRAP_RESTART_GRACE_SECONDS = 35.0
STARTUP_BOOTSTRAP_MAX_RESTARTS = 2
STARTUP_NETWORK_MAX_RESTARTS = 3
STARTUP_BOOTSTRAP_RESTART_COOLDOWN_SECONDS = 15.0
PREPROMPT_BOOTSTRAP_RETRY_DELAY_SECONDS = 5.0
RESUME_BOOTSTRAP_MAX_ROTATIONS = 2
RESUME_BOOTSTRAP_RETRY_DELAY_SECONDS = 5.0
AGY_PANE_STAGGER_SECONDS = 1.5
AGY_ELIGIBILITY_MAX_ATTEMPTS = 3
AGY_ELIGIBILITY_COOLDOWN_SECONDS = 15.0
AGY_TRANSIENT_ERROR_PROBE_SECONDS = 10.0
HUMAN_DECISION_RETRY_WINDOW_SECONDS = 7 * 86_400.0
_AGY_AGENT_KINDS: frozenset[str] = frozenset({"antigravity", "antigravity-cli", "agy"})
_AGY_SEPARATOR_LINE_RE = re.compile(r"^─{3,}$")
_AGY_SPINNER_LINE_RE = re.compile(r"^\s*[\u2801-\u28FF]+\s+\S")
_AGY_BG_TASK_OR_SUBAGENT_LINE_RE = re.compile(
    r"(?:^●\s+\[\d{2}:\d{2}:\d{2}\].*\brunning\b|^●\s+Agent\(|^·\s*[1-9]\d*\s+tasks?\b)",
    re.IGNORECASE,
)
_AGY_BG_INDICATOR_RE = re.compile(
    r"(?:\b(?:tasks|sub):[1-9]\d*\b|^●\s+\[\d{2}:\d{2}:\d{2}\].*\brunning\b|^●\s+Agent\(|^·\s*[1-9]\d*\s+tasks?\b)",
    re.IGNORECASE,
)
_AGY_EMPTY_PROMPT_LINE_RE = re.compile(r"^[>❯›]$")
_AGY_ANY_PROMPT_START_RE = re.compile(r"^[>❯›](?:\s|$)")
_AGY_MORE_TASKS_LINE_RE = re.compile(r"^↓\s*\d+\s+more$", re.IGNORECASE)
_AGY_DISALLOWED_FOOTER_RE = re.compile(
    r"(?:esc\s+to\s+cancel|tab\s+amend|esc\s+skip|navigate|eligibility\s+check)",
    re.IGNORECASE,
)
_AGY_SAFE_STATUS_CHROME_RE = re.compile(
    r"(?:"
    r"\b(?:tasks|sub):\d+\b"
    r"|\b\d+(?:\.\d+)?[kKmM]/\d+(?:\.\d+)?[kKmM]\b"
    r"|Σ\s*\d+(?:\.\d+)?[kKmM]\b"
    r"|↻\s*\d+[dhms]"
    r"|\b[57][hd]\s*\["
    r"|\|\s*(?:\[(?:auto|edits|accept-edits|plan|default|normal|insert)\]|(?:Gemini|Orchestrator)\b|ERR\b)"
    r"|^\?\s+for\s+shortcuts\b"
    r"|^shift\+tab\b"
    r"|^accept\s+edits\b"
    r"|^bypass\s+permissions\b"
    r")",
    re.IGNORECASE,
)

_RECOVERABLE_STARTUP_ERROR_KINDS = (
    "startup_blocked",
    "bootstrap_incomplete",
    "auto_mode_missing",
    "model_mismatch",
    "model_permanently_failed",
    "network_timeout",
    "eligibility_network_error",
)


def _prompt_result_not_started(res: Any) -> bool:
    return isinstance(res, dict) and (res.get("started") is False or res.get("ok") is False)


def is_agy_pane_idle_with_background_task(recent: str | None) -> bool:
    if not isinstance(recent, str) or not recent.strip():
        return False
    cleaned = _ANSI_ESCAPE_RE.sub("", recent)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    bottom_2 = "\n".join(lines[-2:]).lower()
    bottom_8 = "\n".join(lines[-8:]).lower()
    whole_lower = cleaned.lower()
    if "navigate" in bottom_2 and "tab amend" in bottom_2:
        return False
    if "navigate" in bottom_2 and "esc skip" in bottom_2:
        return False
    if (
        "do you trust the contents of this project?" in bottom_8
        and "yes, i trust this folder" in bottom_8
        and "enter confirm" in bottom_8
    ):
        return False
    if "requesting permission for:" in whole_lower and (
        "do you want to proceed?" in whole_lower
        or ("tab amend" in whole_lower and "edit command" in whole_lower)
    ):
        return False
    if "esc to cancel" in bottom_8:
        return False
    if any(_AGY_SPINNER_LINE_RE.search(ln) for ln in lines[-12:]):
        return False
    prompt_idx: int | None = None
    lower_bound = max(1, len(lines) - 12)
    for idx in range(len(lines) - 1, lower_bound - 1, -1):
        if _AGY_ANY_PROMPT_START_RE.search(lines[idx]):
            prompt_idx = idx
            break
    if prompt_idx is None:
        return False
    if not _AGY_EMPTY_PROMPT_LINE_RE.fullmatch(lines[prompt_idx]):
        return False
    if not _AGY_SEPARATOR_LINE_RE.fullmatch(lines[prompt_idx - 1]):
        return False
    if prompt_idx + 1 >= len(lines) or not _AGY_SEPARATOR_LINE_RE.fullmatch(lines[prompt_idx + 1]):
        return False
    footer = lines[prompt_idx + 2 :]
    if not footer:
        return False
    has_bg_indicator = False
    for ln in footer:
        if _AGY_DISALLOWED_FOOTER_RE.search(ln):
            return False
        if _AGY_SEPARATOR_LINE_RE.fullmatch(ln) or _AGY_MORE_TASKS_LINE_RE.fullmatch(ln):
            continue
        if _AGY_BG_TASK_OR_SUBAGENT_LINE_RE.search(ln):
            has_bg_indicator = True
            continue
        if _AGY_SAFE_STATUS_CHROME_RE.search(ln):
            if _AGY_BG_INDICATOR_RE.search(ln):
                has_bg_indicator = True
            continue
        return False
    return has_bg_indicator
_STARTUP_PENDING_META_KEYS = (
    "startup_intake_pending",
    "startup_bootstrap_pending",
    "startup_blocked_panes",
    "startup_recovery_attempts",
    "startup_recovery_last_at",
    "startup_auto_mode_restarts",
    "startup_auto_mode_last_at",
    "startup_bootstrap_restarts",
    "startup_bootstrap_last_at",
)
_AGY_STARTUP_MODEL_ERROR_RE = re.compile(
    r"plan\s+model\s+not\s+specified;\s*you\s+must\s+specify\s+a\s+valid\s+model",
    re.IGNORECASE,
)
_AGY_ERROR_ID_RE = re.compile(r"Error\s+ID:\s*([A-Za-z0-9._-]+)", re.IGNORECASE)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HC_WRAPPER_OPEN_RE = re.compile(r"^(?:<hc\b[^>]*>\s*)+", re.IGNORECASE)
_HC_WRAPPER_CLOSE_RE = re.compile(r"\s*</hc>\s*$", re.IGNORECASE)
_PROGRAMMATIC_CEO_PROMPT_RE = re.compile(
    r"^(?:FACTORY_EVENT(?:\s|$|\{)"
    r"|PROACTIVE_DIGEST(?:\s|$|\{)"
    r"|Load role instructions from(?:\s|$)"
    r"|Process these pending factory events(?:\s|$|:)"
    r"|Continue handling the previous FACTORY_EVENT(?:\s|$))"
)


def _strip_hc_prompt_wrapper(text: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", text or "").strip()
    cleaned = _HC_WRAPPER_OPEN_RE.sub("", cleaned)
    cleaned = _HC_WRAPPER_CLOSE_RE.sub("", cleaned)
    return cleaned.strip()


def _extract_last_ceo_prompt(raw: str) -> str:
    cleaned_raw = _ANSI_ESCAPE_RE.sub("", raw or "")
    lines = cleaned_raw.splitlines()
    last_prompt = ""
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].lstrip()
        if stripped.startswith("> "):
            body = stripped[2:].strip()
            if body:
                if body.lower().startswith("<hc"):
                    candidate = body
                    j = i + 1
                    cont_count = 0
                    while j < n and cont_count < 8:
                        next_line = lines[j]
                        next_stripped = next_line.lstrip()
                        if not next_stripped or next_stripped.startswith("> "):
                            break
                        if not next_line.startswith("  "):
                            break
                        sep = "" if (">" not in candidate and next_stripped.startswith(">")) else " "
                        candidate = f"{candidate}{sep}{next_stripped.strip()}"
                        j += 1
                        cont_count += 1
                    if (">" not in candidate or not _strip_hc_prompt_wrapper(candidate)) and j < n:
                        next_stripped = lines[j].lstrip()
                        if next_stripped and not next_stripped.startswith("> "):
                            sep = "" if (">" not in candidate and next_stripped.startswith(">")) else " "
                            candidate = f"{candidate}{sep}{next_stripped.strip()}"
                            j += 1
                    last_prompt = candidate
                    i = j
                    continue
                last_prompt = body
        i += 1
    return last_prompt


def _is_programmatic_ceo_prompt(raw: str) -> bool:
    last_prompt = _extract_last_ceo_prompt(raw)
    if not last_prompt:
        return False
    unwrapped = _strip_hc_prompt_wrapper(last_prompt)
    if not unwrapped:
        return False
    return bool(_PROGRAMMATIC_CEO_PROMPT_RE.match(unwrapped))
_AGY_PANE_ASSISTANT_PROGRESS_RE = re.compile(
    r"^\s*(?:[○▸]\s*Thought\b|●\s+(?:Ran|Read|Explored|Edited|Wrote|Called|Created|Updated|Searched|Agent|Listed|Checked)\b|…\s+\d+\s+more\s+actions\b)",
    re.IGNORECASE,
)
_AGY_PANE_CHROME_LINE_RE = re.compile(
    r"(?:"
    r"^[\s─━═▀▄╭╮╰╯│┃├┤┬┴┼⎿⚠·•]+$"
    r"|^\s*[>❯›]\s*$"
    r"|^\s*┃"
    r"|^\s*\[hc\]\s+incomplete\b"
    r"|^\s*Error\s+ID:\s*[A-Za-z0-9._-]+\s*$"
    r"|^\s*⚠\s*(?:Warning|Eligibility\s+Check)\b"
    r"|^\s*⎿\s*(?:model\s+\S+\s+is\s+not\s+recognized\b|Eligibility\s+check\s+failed\b)"
    r"|^\s*model\s+in\s+settings\.\s*(?:Ignoring\s+the\s+flag\.?)?\s*$"
    r"|^\s*[\"']?https?://[^\s\"']*loadCodeAssist[\"']?:"
    r"|\b\d+(?:\.\d+)?[kKmM]/\d+(?:\.\d+)?[kKmM]\b"
    r"|(?:shift\+tab|ctrl\+[a-z]|esc\s+to\s+(?:cancel|dismiss)|\?\s+for\s+shortcuts|accept\s+edits|bypass\s+permissions)"
    r"|\|\s*(?:\[(?:auto|edits|accept-edits|plan|default|normal|insert)\]|(?:Gemini|Orchestrator)\b|sub:\d+|tasks:\d+|ERR\b)"
    r"|Σ\s*\d+(?:\.\d+)?[kKmM]\b"
    r"|↻\s*\d+[dhms]"
    r"|\b[57][hd]\s*\["
    r")",
    re.IGNORECASE,
)


_AGY_MODEL_ERROR_WIDGET_LINE_RE = re.compile(
    r"(?:⚠|failed\s+to\s+construct\s+executor)",
    re.IGNORECASE,
)


def _detect_pane_model_error(recent: str | None, *, pane_id: str = "") -> dict[str, Any] | None:
    """Detect an active AGY plan-model-not-specified error at the tail of a pane."""
    if not isinstance(recent, str) or not recent.strip():
        return None
    cleaned = _ANSI_ESCAPE_RE.sub("", recent)
    matches = list(_AGY_STARTUP_MODEL_ERROR_RE.finditer(cleaned))
    if not matches:
        return None
    last_match = matches[-1]
    line_start = cleaned.rfind("\n", 0, last_match.start()) + 1
    line_prefix = cleaned[line_start : last_match.start()]
    prev_non_empty = [ln.strip() for ln in cleaned[:line_start].splitlines() if ln.strip()][-2:]
    has_widget_marker = bool(
        _AGY_MODEL_ERROR_WIDGET_LINE_RE.search(line_prefix)
        or any(_AGY_MODEL_ERROR_WIDGET_LINE_RE.search(ln) for ln in prev_non_empty)
    )
    if not has_widget_marker:
        return None
    tail_after = cleaned[last_match.end() :]
    for raw_line in tail_after.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _AGY_PANE_ASSISTANT_PROGRESS_RE.search(line):
            return None
        if not _AGY_PANE_CHROME_LINE_RE.search(line):
            return None
    tail_from_err = cleaned[last_match.start() :]
    id_match = _AGY_ERROR_ID_RE.search(tail_from_err)
    err_sig = (
        id_match.group(1)
        if id_match
        else hashlib.sha256(f"{pane_id}|{tail_from_err.strip()}".encode("utf-8")).hexdigest()[:16]
    )
    elig_window = cleaned[max(0, last_match.start() - 400) :]
    return {
        "err_sig": err_sig,
        "excerpt": tail_from_err.strip()[:500],
        "has_eligibility_error": bool(AGY_ELIGIBILITY_ERROR_RE.search(elig_window)),
    }


_AGY_ELIGIBILITY_WIDGET_LINE_RE = re.compile(
    r"(?:⚠\s*Eligibility\s+Check\b|^\s*[⎿⚠])",
    re.IGNORECASE,
)


def _detect_pane_eligibility_error(recent: str | None, *, pane_id: str = "") -> dict[str, Any] | None:
    """Detect an active AGY Eligibility Check / loadCodeAssist error at the tail of a pane."""
    if not isinstance(recent, str) or not recent.strip():
        return None
    cleaned = _ANSI_ESCAPE_RE.sub("", recent)
    matches = list(AGY_ELIGIBILITY_ERROR_RE.finditer(cleaned))
    if not matches:
        return None
    last_match = matches[-1]
    line_start = cleaned.rfind("\n", 0, last_match.start()) + 1
    line_prefix = cleaned[line_start : last_match.start()]
    prev_non_empty = [ln.strip() for ln in cleaned[:line_start].splitlines() if ln.strip()][-2:]
    has_widget_marker = bool(
        _AGY_ELIGIBILITY_WIDGET_LINE_RE.search(line_prefix)
        or any(_AGY_ELIGIBILITY_WIDGET_LINE_RE.search(ln) for ln in prev_non_empty)
    )
    if not has_widget_marker:
        return None
    error_kind = classify_agy_eligibility_error(last_match.group(0))
    if not error_kind:
        return None
    tail_after = cleaned[last_match.end() :]
    for raw_line in tail_after.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _AGY_PANE_ASSISTANT_PROGRESS_RE.search(line):
            return None
        if not _AGY_PANE_CHROME_LINE_RE.search(line):
            return None
    excerpt = last_match.group(0).strip()[:500]
    id_match = _AGY_ERROR_ID_RE.search(cleaned[last_match.start() :])
    if id_match:
        err_sig = f"{pane_id}:{error_kind}:{id_match.group(1)}"
    else:
        norm = _normalize_excerpt_for_hash(excerpt)
        digest = hashlib.sha256(f"{pane_id}|{error_kind}|{len(matches)}|{norm}".encode("utf-8")).hexdigest()[:16]
        err_sig = f"{error_kind}:{len(matches)}:{digest}"
    return {
        "error_kind": error_kind,
        "match_count": len(matches),
        "excerpt": excerpt,
        "err_sig": err_sig,
    }


def _clear_startup_pending_meta(meta: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    cleaned = dict(meta or {})
    changed = False
    for key in _STARTUP_PENDING_META_KEYS:
        if key in cleaned:
            cleaned.pop(key, None)
            changed = True
    return cleaned, changed
_PREREQUISITE_BLOCKER_RE = re.compile(
    r"(?:"
    r"cross-repo prerequisite"
    r"|prerequisite required"
    r"|prerequisite rebuild"
    r"|waiting on producer"
    r"|not onboarded"
    r"|un-onboarded"
    r"|no newer fixed tags"
    r"|must rebuild and publish"
    r"|separate forgejo producer"
    r")",
    re.IGNORECASE,
)
LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES: tuple[str, ...] = (
    "wiki_queue_failed",
    "honcho_closeout_failed",
    "honcho_not_configured",
    "git_freshness",
    "git_freshness_fallback",
)
NON_ATTENTION_ALERT_SOURCES: frozenset[str] = frozenset(
    {
        "git_freshness",
        "git_freshness_fallback",
    }
)
from .git_freshness import (
    RepoFreshness,
    RepoHealResult,
    RepoPullResult,
    SpawnBaseResolution,
    auto_pull_repo,
    git_head_commit_timestamp,
    heal_repo,
    probe_local_repo_freshness,
    resolve_origin_base,
    summarize_repo_freshness,
    summarize_repo_heal,
)
from .ssh_mux import (
    DEFAULT_GIT_FETCH_TIMEOUT_S,
    DEFAULT_GIT_RETRY_ATTEMPTS,
    DEFAULT_GIT_RETRY_BACKOFF_S,
    is_transient_git_transport_error,
    run_git_with_transient_retry,
)

DEFAULT_GIT_FRESHNESS_INTERVAL_S = 900.0
DEFAULT_GIT_FRESHNESS_WORKER_INTERVAL_S = 1800.0
DEFAULT_GIT_FRESHNESS_MASTER_OFFSET_S = 180.0
DEFAULT_GIT_FRESHNESS_BEADS_OFFSET_S = 120.0
DEFAULT_GIT_AUTO_HEAL_MIN_AGE_S = 86400.0
from .herdr_backends import (
    AGY_ELIGIBILITY_ERROR_RE,
    _probe_hc,
    agy_model_matches_label,
    classify_agy_eligibility_error,
    with_user_local_path,
)
from .herdr_client import HerdrClient, HerdrError
from .kube_watch import (
    KubeWatchConfig,
    KubeWatcher,
    is_operator_skip_decision,
    load_kube_watch_config,
    record_kube_watch_operator_skip,
)
from .llm_router import FlashRouter
from .osc7577 import (
    agy_conversation_exists,
    build_agy_resume_args,
    is_valid_agy_session_id,
)
from .boot_recovery import (
    auto_recover_on_boot_enabled,
    build_reboot_recovery_prompt,
    classify_lane_for_boot_recovery,
    detect_boot_transition,
    is_in_boot_network_grace,
    wait_for_network_ready,
)
from .proactive import (
    ProactiveConfig,
    build_routing_hints,
    compute_candidate_tier_facts,
    detect_heavy_build_requirements,
    evaluate_proactive_tick,
    execute_proactive_plan,
    gather_proactive_candidates,
    gather_proactive_host_issue_paths,
    gather_proactive_worker_repo_paths,
    load_proactive_config,
    merge_proactive_closed_issues,
    rank_workers_for_heavy_build,
    reconcile_interrupted_proactive_digests,
    reconcile_proactive_proposals,
    reconcile_stale_alerts,
    worker_beats_local_for_heavy_build,
)
from .jev_questions import (
    MODEL_BRAIN,
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    MODEL_CEO,
    MODEL_ORCHESTRATOR,
    FactoryJevRouter,
    agy_model_args,
    model_effort_for,
    promote_model_tier,
)
from .ledger import (
    AgyStartupErrorRecord,
    FactoryLedger,
    LaneRecord,
    PiTeamRunAdapter,
    TokenUsageRecord,
    acquire_watch_lock,
    is_watch_running,
    release_watch_lock,
    remove_watch_pid,
    watch_lock_path,
    watch_pid_path,
    write_watch_pid,
)
from .progress import ProgressSnapshot, resolve_lane_progress
from .permissions_stats import infer_resolution_outcome, parse_permission_prompt
from .releases import (
    RELEASE_FAILED_STATUSES,
    RELEASE_SETTLED_STATUSES,
    is_release_settled,
    ReleaseWatcher,
    build_release_remediation_bead,
    classify_remediation_target,
    commit_matches_trigger_paths,
    is_release_approval_stalled,
    is_release_auto_remediable,
    is_release_needs_operator_decision,
    read_deploy_log_tail,
    release_remediation_scope_key,
    resolve_deploy_target,
    should_auto_deploy_stage,
)
from .repo_policy import copy_worktree_includes, effective_delivery_mode, resolve_repo_policy
from .stats import (
    SIDEBAR_AUX_TOKENS,
    SIDEBAR_STALE_IDLE_SECONDS,
    SIDEBAR_TOKENS,
    compute_stats,
    format_hq_sidebar_badge,
    format_lane_sidebar_badge,
    is_cleanup_hold,
    render_compact_kpis,
)
from .skills_inventory import is_skill_telemetry_enabled
from .telemetry import (
    classify_failure_category,
    collect_lane_skill_usage,
    collect_lane_token_usage,
    compute_pipeline_version,
    format_agent_name,
    record_pipeline_version,
)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
MAX_REPAIRS_PER_FINDING = 2
REVIEW_FORMAT_MAX_RETRIES = 2
MAX_TOTAL_ROUNDS = 6
ROTATE_AFTER_ROUND = 2
CLEANUP_AUDIT_VERSION = 2
CLEANUP_TRANSIENT_RETRY_S = 60.0
CLEANUP_TRANSIENT_MAX_RETRIES = 2
CLEANUP_TRANSIENT_COOLDOWN_RETRY_S = 600.0
DEFAULT_WIKI_LOCK_STALE_SECONDS = 600.0
INTAKE_IDLE_GRACE_SECONDS = 15.0
FLEET_WATCH_REVIVE_COOLDOWN_S = 120.0
FLEET_DOTFILES_AUTO_SYNC_COOLDOWN_S = 1800.0
DEFAULT_HQ_ROTATE_CONTEXT_TOKENS = 250_000
DEFAULT_HQ_ROTATE_MIN_CONTEXT_TOKENS = 90_000
DEFAULT_HQ_ROTATE_TURNS = 120
DEFAULT_HQ_ROTATE_AGE_SECONDS = 43_200.0
DEFAULT_HQ_ROTATE_QUIET_SECONDS = 60.0
HQ_ROTATE_CHECK_INTERVAL_S = 60.0
HQ_ROTATE_COOLDOWN_S = 300.0
HQ_ROTATE_LOCK_STALE_SECONDS = 180.0
DEFAULT_CEO_REWAKE_COOLDOWN_S = 90.0
MAX_CEO_INBOX_BATCH = 3
_COMPLETED_AT_RE = re.compile(r"Completed At:\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))")
_GENERIC_INTAKE_SUMMARY = "Waiting for user intake answers in task pane"

HERDR_APP_ALLOW_RULES: tuple[str, ...] = (
    "command(hc ls)",
    "command(hc get)",
    "command(hc read)",
    "command(hc send)",
    "command(hc machine ls)",
    "command(hc file read)",
    "command(herdr-app ls)",
    "command(herdr-app status)",
)

HERDR_APP_DENY_RULES: tuple[str, ...] = (
    "command(hc server stop)",
    "command(hc server restart)",
    "command(hc kill)",
    "command(herdr-app do app.quit)",
    "command(herdr-app do window.close)",
)

_GIT_C_PATH_RE = r'''( +([A-Za-z0-9._/~@:+-]+|"[A-Za-z0-9._/~@:+ -]+"|'[A-Za-z0-9._/~@:+ -]+')|[A-Za-z0-9._/~@:+-]+)'''
_GIT_SAFE_FLAGS_RE = rf"( +(-C{_GIT_C_PATH_RE}|--no-pager|-P))+"
_GIT_SAFE_OPT_FLAGS_RE = rf"( +(-C{_GIT_C_PATH_RE}|--no-pager|-P))*"
_GIT_READONLY_SUBCMD_RE = r"(status|diff|log|show|rev-parse|merge-tree|worktree +list|fetch|ls-files|ls-remote|rev-list|grep)"
_GIT_READONLY_CMD_RE = rf"git{_GIT_SAFE_OPT_FLAGS_RE} +{_GIT_READONLY_SUBCMD_RE}( +[^;&|`$<>\r\n]+)?"
_GIT_READONLY_CHAIN_ALLOW_RULE = rf"command(regex:^{_GIT_READONLY_CMD_RE}( +&& +{_GIT_READONLY_CMD_RE})+$)"
_DOCKER_READONLY_INSPECT_CMD_RE = r"docker +(manifest +inspect|inspect)( +[^ ;&|`$<>\r\n]+)+"
LANE_DOCKER_READONLY_ALLOW_RULES: tuple[str, ...] = (
    rf"command(regex:^{_DOCKER_READONLY_INSPECT_CMD_RE}( +&& +{_DOCKER_READONLY_INSPECT_CMD_RE})+$)",
)
_GIT_GLOBAL_OPT_RE = (
    r'''( +('''
    r'''(-C|-c|--git-dir|--work-tree|--namespace|--exec-path|--super-prefix|--config-env|--attr-source)'''
    r'''( +("[^"]*"|'[^']*'|[^ ]+)|=("[^"]*"|'[^']*'|[^ ]+)|("[^"]*"|'[^']*'|[^ ]+))'''
    r'''|-[A-Za-z0-9-]+(=("[^"]*"|'[^']*'|[^ ]+))?'''
    r'''))*'''
)

GIT_CEO_ALLOW_RULES: tuple[str, ...] = (
    "command(git status)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
    "command(git branch)",
    "command(git rev-parse)",
    "command(git merge-tree)",
    "command(git worktree list)",
    "command(git fetch)",
    "command(git pull --ff-only)",
    "command(git ls-files)",
    "command(git rev-list)",
    "command(git grep)",
    f"command(regex:^git{_GIT_SAFE_FLAGS_RE} +(status|diff|log|show|branch|rev-parse|merge-tree|worktree +list|fetch|pull +--ff-only|ls-files|rev-list|grep)( +[^;&|`$<>\\r\\n]+)?$)",
    _GIT_READONLY_CHAIN_ALLOW_RULE,
)

_RELPATH_RE = r"([A-Za-z0-9_-][A-Za-z0-9._-]*/)*[A-Za-z0-9_-][A-Za-z0-9._-]*"

LANE_SCRIPTS_ALLOW_RULES: tuple[str, ...] = (
    rf"command(regex:^(bash +)?(\./)?scripts/{_RELPATH_RE}( +[^;&|`$<>\r\n]+)?$)",
)

_CURL_OPT_RE = (
    r"(-[sSLfiI]+"
    r"|--(head|silent|show-error|fail|location|include)"
    r"|(-m|--max-time|--connect-timeout)( +|=)[0-9]+(\.[0-9]+)?"
    r'''|(-x|--proxy)( +|=)(http://(127\.0\.0\.1|localhost)(:[0-9]+)?|"http://(127\.0\.0\.1|localhost)(:[0-9]+)?"|'http://(127\.0\.0\.1|localhost)(:[0-9]+)?')'''
    r'''|((-H|-A) +|(--header|--user-agent)( +|=))([A-Za-z0-9][A-Za-z0-9._/:,=+-]*|"[A-Za-z0-9][A-Za-z0-9._/:@,=;+ ()*-]*"|'[A-Za-z0-9][A-Za-z0-9._/:@,=;+ ()*-]*')'''
    rf'''|(-o +|--output( +|=))(/dev/null|/tmp/{_RELPATH_RE}|"/tmp/{_RELPATH_RE}"|'/tmp/{_RELPATH_RE}'))'''
)
_CURL_URL_RE = (
    r'''(https?://[A-Za-z0-9._~:/?#\[\]@!+,=%-]+'''
    r'''|"https?://[A-Za-z0-9._~:/?#\[\]@!&()*+,=%-]+"'''
    r"""|'https?://[A-Za-z0-9._~:/?#\[\]@!&()*+,=%-]+')"""
)

_SAFE_PIPE_PATTERN_RE = r'''([A-Za-z0-9._:/@+=][A-Za-z0-9._:/@+=-]*|'[^-'\r\n][^'\r\n]*'|"[^-"$`\\\r\n][^"$`\\\r\n]*")'''
_SAFE_PIPE_ANY_ARG_RE = r'''([A-Za-z0-9._:/@+=-]+|'[^'\r\n]+'|"[^"$`\\\r\n]+")'''
_CURL_PIPE_JQ_FLAG_RE = (
    r"(-[rcSMsenCa]+|--(raw-output|compact-output|slurp|exit-status|sort-keys|monochrome-output|color-output|null-input|tab))"
)
_CURL_PIPE_JQ_FILTER_RE = r'''(\.[A-Za-z0-9_.\[\]]*|'[^-'\r\n][^'\r\n]*'|"[^-"$`\\\r\n][^"$`\\\r\n]*")'''
_CURL_PIPE_JQ_STAGE_RE = rf"jq( +{_CURL_PIPE_JQ_FLAG_RE})*( +{_CURL_PIPE_JQ_FILTER_RE})?"
_CURL_PIPE_GREP_OPT_RE = (
    r"(-[iEvFnoqchHlwxs]+"
    r"|-(A|B|C|m)( +|=)?[0-9]+"
    r"|--(ignore-case|extended-regexp|fixed-strings|invert-match|line-number|only-matching|count|quiet|silent|no-filename|with-filename|word-regexp|line-regexp)"
    r"|--(max-count|after-context|before-context|context)( +|=)[0-9]+)"
)
_CURL_PIPE_RG_OPT_RE = (
    r"(-[ivFnoqchHlwxs]+"
    r"|-(A|B|C|m)( +|=)?[0-9]+"
    r"|--(ignore-case|fixed-strings|invert-match|line-number|only-matching|count|quiet|no-filename|with-filename|word-regexp|line-regexp)"
    r"|--(max-count|after-context|before-context|context)( +|=)[0-9]+)"
)
_CURL_PIPE_GREP_STAGE_RE = (
    rf"(grep( +{_CURL_PIPE_GREP_OPT_RE})*"
    rf"(( +-e +{_SAFE_PIPE_ANY_ARG_RE})+| +-- +{_SAFE_PIPE_ANY_ARG_RE}| +{_SAFE_PIPE_PATTERN_RE})"
    rf"( +{_CURL_PIPE_GREP_OPT_RE})*"
    rf"|rg( +{_CURL_PIPE_RG_OPT_RE})*"
    rf"(( +-e +{_SAFE_PIPE_ANY_ARG_RE})+| +-- +{_SAFE_PIPE_ANY_ARG_RE}| +{_SAFE_PIPE_PATTERN_RE})"
    rf"( +{_CURL_PIPE_RG_OPT_RE})*)"
)
_CURL_PIPE_HEAD_TAIL_STAGE_RE = r"(head|tail)( +(-[qv]+|-(n|c)( +|=)?[+-]?[0-9]+|-[0-9]+|--(lines|bytes)( +|=)[+-]?[0-9]+))*"
_CURL_PIPE_SORT_STAGE_RE = (
    r"sort( +(-[rufnVhbgMdi]+"
    r"|--(reverse|unique|version-sort|numeric-sort|general-numeric-sort|human-numeric-sort|ignore-case)"
    r"|-k( +|=)?[0-9.,A-Za-z]+"
    r'''|-t( +|=)?([^;&|`$<>\s'"\\]|'[^'\r\n]+'|"[^"$`\\\r\n]+")))*'''
)
_CURL_PIPE_UNIQ_STAGE_RE = r"uniq( +(-[cduif]+|--(count|repeated|unique|ignore-case)))*"
_CURL_PIPE_WC_STAGE_RE = r"wc( +-[lwcmL]+)*"
_CURL_PIPE_CUT_STAGE_RE = (
    r'''cut( +(-s|-(d|f|c|b)( +|=)?([A-Za-z0-9.,:_/-]+|'[^'\r\n]+'|"[^"$`\\\r\n]+")))+'''
)
_CURL_PIPE_TR_STAGE_RE = (
    r'''tr( +-[dsct]+)*( +([A-Za-z0-9._:/@+\\-]+|'[^'\r\n]+'|"[^"$`\\\r\n]+")){1,2}'''
)
_CURL_PIPE_STAGE_RE = (
    rf"( *\| *({_CURL_PIPE_JQ_STAGE_RE}"
    rf"|{_CURL_PIPE_GREP_STAGE_RE}"
    rf"|{_CURL_PIPE_HEAD_TAIL_STAGE_RE}"
    rf"|{_CURL_PIPE_SORT_STAGE_RE}"
    rf"|{_CURL_PIPE_UNIQ_STAGE_RE}"
    rf"|{_CURL_PIPE_WC_STAGE_RE}"
    rf"|{_CURL_PIPE_CUT_STAGE_RE}"
    rf"|{_CURL_PIPE_TR_STAGE_RE}))"
)

LANE_CURL_READONLY_ALLOW_RULES: tuple[str, ...] = (
    rf"command(regex:^curl( +{_CURL_OPT_RE})* +{_CURL_URL_RE}( +{_CURL_OPT_RE})*({_CURL_PIPE_STAGE_RE})*( *\|\| *true)?$)",
)

_GIT_CLONE_OPT_RE = (
    r"(--depth( +|=)[0-9]+"
    r"|(-b|--branch)( +|=)[A-Za-z0-9._/@+-]+"
    r"|--(single-branch|no-tags|quiet|bare|no-checkout|recurse-submodules|shallow-submodules)"
    r"|-[qn]"
    r"|--filter=[A-Za-z0-9._:=+-]+)"
)

LANE_GIT_CLONE_ALLOW_RULES: tuple[str, ...] = (
    rf"command(regex:^git +clone( +{_GIT_CLONE_OPT_RE})* +https?://[A-Za-z0-9._~:/@+-]+( +(/tmp/{_RELPATH_RE}|(\./)?{_RELPATH_RE}))?$)",
)

GIT_LANE_ALLOW_RULES: tuple[str, ...] = (
    "command(git status)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
    "command(git rev-parse)",
    "command(git merge-tree)",
    "command(git branch)",
    "command(git fetch)",
    "command(git worktree list)",
    "command(git pull --ff-only)",
    "command(git add)",
    "command(git commit)",
    "command(git rev-list)",
    "command(git ls-files)",
    "command(git ls-remote)",
    "command(git check-ignore)",
    "command(git merge)",
    "command(git rebase)",
    "command(git checkout)",
    "command(git switch)",
    "command(git stash)",
    "command(git tag)",
    "command(git remote)",
    "command(git config --get)",
    "command(git config --list)",
    "command(git cherry-pick)",
    "command(git mv)",
    "command(git rm)",
    "command(git restore)",
    "command(git apply)",
    "command(git grep)",
    f"command(regex:^git{_GIT_SAFE_FLAGS_RE} +(status|diff|log|show|rev-parse|merge-tree|branch|fetch|worktree +list|pull +--ff-only|add|commit|rev-list|ls-files|ls-remote|check-ignore|merge|rebase|checkout|switch|stash|tag|remote|config +(--get|--list)|cherry-pick|mv|rm|restore|apply|grep)( +[^;&|`$<>\\r\\n]+)?$)",
    _GIT_READONLY_CHAIN_ALLOW_RULE,
    *LANE_GIT_CLONE_ALLOW_RULES,
)

GIT_FLAG_INJECTION_HARD_DENY_RULES: tuple[str, ...] = (
    rf"command(regex:^([^;&|`$<>\r\n]*&& +)?git{_GIT_GLOBAL_OPT_RE} +(fetch|ls-remote)( +[^ ;&|`$<>\r\n]+)* +(--upload-pack|--exec)(=[^ ;&|`$<>\r\n]*)?( +|$).*$)",
    rf"command(regex:^([^;&|`$<>\r\n]*&& +)?git{_GIT_GLOBAL_OPT_RE} +(diff|log|show)( +[^ ;&|`$<>\r\n]+)* +(--ext-diff|--output(=[^ ;&|`$<>\r\n]*)?)( +|$).*$)",
    rf"command(regex:^([^;&|`$<>\r\n]*&& +)?git{_GIT_GLOBAL_OPT_RE} +grep( +[^ ;&|`$<>\r\n]+)* +(-O[^ ;&|`$<>\r\n]*|--open-files-in-pager(=[^ ;&|`$<>\r\n]*)?)( +|$).*$)",
)

GIT_CEO_HARD_DENY_RULES: tuple[str, ...] = (
    "command(git commit)",
    "command(git push)",
    "command(git reset)",
    "command(git checkout)",
    "command(git rebase)",
    "command(git merge)",
    f"command(regex:^git{_GIT_GLOBAL_OPT_RE} +(commit|push|reset|checkout|rebase|merge)( .*)?$)",
    *GIT_FLAG_INJECTION_HARD_DENY_RULES,
)

GIT_LANE_HARD_DENY_RULES: tuple[str, ...] = (
    "command(git push --force)",
    "command(git push -f)",
    "command(git reset --hard)",
    "command(git worktree remove)",
    rf'''command(regex:^git{_GIT_GLOBAL_OPT_RE} +push( +("[^"]*"|'[^']*'|[^ ]+))* +(--force|-[A-Za-z0-9]*f[A-Za-z0-9]*)( .*)?$)''',
    rf'''command(regex:^git{_GIT_GLOBAL_OPT_RE} +push( +("[^"]*"|'[^']*'|[^ ]+))* +["']?\+[^ ]*( .*)?$)''',
    rf'''command(regex:^git{_GIT_GLOBAL_OPT_RE} +reset( +("[^"]*"|'[^']*'|[^ ]+))* +--hard( .*)?$)''',
    f"command(regex:^git{_GIT_GLOBAL_OPT_RE} +worktree +remove( .*)?$)",
    rf'''command(regex:^git{_GIT_GLOBAL_OPT_RE} +clean$)''',
    rf'''command(regex:^git{_GIT_GLOBAL_OPT_RE} +clean( +(--force|--dry-run|--interactive|-[A-Za-z0-9]*[fdxXieqn][A-Za-z0-9]*))*( +(--force|--interactive|-[A-Za-z0-9]*[fdxXie][A-Za-z0-9]*))( .*)?$)''',
    *GIT_FLAG_INJECTION_HARD_DENY_RULES,
)

CEO_BD_ALLOW_RULE = r"command(regex:^bd( +(--cwd|--repo)( +|=)[^;&|`$<>\r\n ]+)+ +(show|list|ready|count|search|create|comments)( +[^;&|`$<>\r\n]+)?$)"
PROACTIVE_BD_ALLOW_RULE = r"command(regex:^bd( +(--cwd|--repo)( +|=)[^;&|`$<>\r\n ]+)+ +(show|list|ready|count|search|create|update|close|label|comments|dolt +(pull|push))( +[^;&|`$<>\r\n]+)?$)"

_KUBECTL_SAFE_GLOBAL_OPT_RE = (
    r"(--context( +|=)[A-Za-z0-9._-]+"
    r"|(-n|--namespace)( +|=)[A-Za-z0-9._-]+"
    r"|--request-timeout( +|=)[0-9]+(\.[0-9]+)?(ns|us|ms|s|m|h)?)"
)
_KUBECTL_SAFE_ARG_RE = r'''([^ ;&|`$<>\r\n'"]+|'[^'\r\n]*'|"[^"$`\\\r\n]*")+'''
_KUBECTL_READONLY_VERBS_RE = r"(kustomize|get|describe|logs|explain|diff|top|version|api-resources|cluster-info|events|rollout +(status|history))"

KUBECTL_READONLY_ALLOW_RULES: tuple[str, ...] = (
    "command(kubectl kustomize)",
    "command(kubectl get)",
    "command(kubectl describe)",
    "command(kubectl logs)",
    "command(kubectl explain)",
    "command(kubectl diff)",
    "command(kubectl top)",
    "command(kubectl version)",
    "command(kubectl api-resources)",
    "command(kubectl cluster-info)",
    "command(kubectl events)",
    "command(kubectl config get-contexts)",
    "command(kubectl config current-context)",
    "command(kubectl rollout status)",
    "command(kubectl rollout history)",
    r"command(regex:^kubectl --context [A-Za-z0-9._-]+ (kustomize|get|describe|logs|explain|diff|top|version|api-resources|cluster-info|events|rollout (status|history))$)",
    r"command(regex:^kubectl --context [A-Za-z0-9._-]+ (kustomize|get|describe|logs|explain|diff|top|version|api-resources|cluster-info|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    r"command(regex:^kubectl --context=[A-Za-z0-9._-]+ (kustomize|get|describe|logs|explain|diff|top|version|api-resources|cluster-info|events|rollout (status|history))$)",
    r"command(regex:^kubectl --context=[A-Za-z0-9._-]+ (kustomize|get|describe|logs|explain|diff|top|version|api-resources|cluster-info|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    r"command(regex:^kubectl --context [A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history))$)",
    r"command(regex:^kubectl --context [A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    r"command(regex:^kubectl --context=[A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history))$)",
    r"command(regex:^kubectl --context=[A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    r"command(regex:^kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (--context [A-Za-z0-9._-]+|--context=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history))$)",
    r"command(regex:^kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (--context [A-Za-z0-9._-]+|--context=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    r"command(regex:^kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history))$)",
    r"command(regex:^kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (kustomize|get|describe|logs|explain|diff|top|events|rollout (status|history)) [^;&|`$<>\r\n]+$)",
    rf"command(regex:^kubectl( +{_KUBECTL_SAFE_GLOBAL_OPT_RE})* +{_KUBECTL_READONLY_VERBS_RE}( +{_KUBECTL_SAFE_ARG_RE})*({_CURL_PIPE_STAGE_RE})*( *\|\| *true)?$)",
)

KUBECTL_MUTATING_DENY_RULES: tuple[str, ...] = (
    "command(kubectl apply)",
    "command(kubectl delete)",
    "command(kubectl patch)",
    "command(kubectl replace)",
    "command(kubectl edit)",
    "command(kubectl scale)",
    "command(kubectl exec)",
    "command(kubectl rollout restart)",
    "command(kubectl rollout undo)",
    "command(kubectl rollout pause)",
    "command(kubectl rollout resume)",
    "command(regex:kubectl --context [A-Za-z0-9._-]+ (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl --context [A-Za-z0-9._-]+ (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl --context=[A-Za-z0-9._-]+ (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl --context=[A-Za-z0-9._-]+ (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl --context [A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl --context [A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl --context=[A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl --context=[A-Za-z0-9._-]+ ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (--context [A-Za-z0-9._-]+|--context=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (--context [A-Za-z0-9._-]+|--context=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy))",
    "command(regex:kubectl ((-n|--namespace) [A-Za-z0-9._-]+|--namespace=[A-Za-z0-9._-]+) (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl .* (apply|delete|patch|replace|edit|scale|exec|rollout (restart|undo|pause|resume)|cordon|drain|taint|label|annotate|create|set|cp|port-forward|proxy) .*)",
    "command(regex:kubectl rollout .* (restart|undo|pause|resume))",
    "command(regex:kubectl rollout .* (restart|undo|pause|resume) .*)",
    "command(regex:kubectl .* rollout .* (restart|undo|pause|resume))",
    "command(regex:kubectl .* rollout .* (restart|undo|pause|resume) .*)",
)

KUBECTL_SECRET_DENY_RULES: tuple[str, ...] = (
    "command(kubectl get secret)",
    "command(kubectl get secrets)",
    "command(kubectl describe secret)",
    "command(kubectl describe secrets)",
    r'''command(regex:^kubectl( +[^ ]+)* +(get|describe)( +[^ ]+)* +['"]?([^ '"]*,)?secrets?(?:\.[A-Za-z0-9._-]+)?([,'"/ ].*)?$)''',
    r'''command(regex:^kubectl( +[^ ]+)* +get( +[^ ]+)* +--raw(?:=| +)[^ ]*/secrets([/?'" ].*)?$)''',
)

CEO_HARD_DENY: tuple[str, ...] = (
    "write_file(*)",
    "command(ssh)",
    "command(scp)",
    "command(rsync)",
    "command(sudo)",
    "command(python3)",
    "command(python)",
    *GIT_CEO_HARD_DENY_RULES,
    "command(rm)",
    "command(mv)",
    "command(cp)",
    "command(chmod)",
    *KUBECTL_MUTATING_DENY_RULES,
    *KUBECTL_SECRET_DENY_RULES,
    "command(herdr server stop)",
    "command(hc exec)",
    "command(hc run)",
    *HERDR_APP_DENY_RULES,
)

LANE_HARD_DENY: tuple[str, ...] = (
    "command(herdr server stop)",
    "command(hc exec)",
    "command(hc run)",
    *HERDR_APP_DENY_RULES,
    *GIT_LANE_HARD_DENY_RULES,
    *KUBECTL_MUTATING_DENY_RULES,
    "write_file({wiki_dir}/RO)",
)

_SHELL_APPS = frozenset(
    {"sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "ash", "nu", "nushell", "pwsh"}
)
_ACTIVE_AGENT_STATUSES = frozenset({"idle", "working", "blocked", "done"})


_BRIEF_SCOPE_RE = re.compile(
    r"""(?x)
    [/\\][A-Za-z0-9_.\-]+
    | (?:^|[\s(`"'])\.[A-Za-z_][A-Za-z0-9_.\-]*
    | \.(?:py|md|ya?ml|json|toml|go|rs|js|ts|sh|cfg|conf|lock)\b
    | \b(?:AGENTS\.md|CLAUDE\.md|Makefile|Dockerfile|pyproject\.toml|Cargo\.toml)\b
    | \b(?:component|module|package|service|endpoint|route|api|script|function|chart|image|kustomization|workflow)\b
    """,
    re.IGNORECASE,
)
_BRIEF_ACCEPTANCE_RE = re.compile(
    r"\b(?:acceptance\s+criteria|verify|verification|validate|validation|test(?:s|ing|ed)?|assert(?:s|ion)?|expected\s+(?:result|behavior|output|exit)|exit[- ]?code|checks?\s+(?:green|pass)|passes?|reproduce|reproduction)\b",
    re.IGNORECASE,
)


def merge_body_with_user_note(body: str, user_note: str) -> str:
    clean_note = str(user_note or "").strip()
    raw_body = str(body or "")
    if not clean_note:
        return raw_body
    if not raw_body.strip():
        return clean_note
    if raw_body.strip() == clean_note or f"## Operator Instructions\n{clean_note}" in raw_body:
        return raw_body
    return f"{raw_body.rstrip()}\n\n## Operator Instructions\n{clean_note}"


def _compute_brief_quality(title: str, body: str) -> bool:
    """Deterministic vagueness check for a spawn brief.

    A brief is concrete (True) when it names a file/component or carries
    acceptance criteria. Vague briefs name neither and must be held for intake
    questions rather than auto-planned.
    """
    text = f"{title}\n{body or ''}".strip()
    has_scope = bool(_BRIEF_SCOPE_RE.search(text))
    has_acceptance = bool(_BRIEF_ACCEPTANCE_RE.search(text))
    return has_scope or has_acceptance


def _is_live_coding_agent(agent: Any) -> bool:
    if not isinstance(agent, dict):
        return False
    app = agent.get("agent")
    status = str(agent.get("agent_status") or agent.get("status") or "").strip().lower()
    if isinstance(app, str) and app.strip():
        if Path(app.strip()).name.lower() in _SHELL_APPS and status not in _ACTIVE_AGENT_STATUSES:
            return False
        return True
    return status in _ACTIVE_AGENT_STATUSES or bool(agent.get("name"))


def _looks_like_permission_prompt(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "requesting permission for:",
            "run this command?",
            "approve bash:",
            "always allow in this conversation",
            "persist to settings.json",
            "no, cancel",
            "tab amend",
            "edit command",
            "do you want to proceed?",
            "do you trust the contents of this project?",
            "yes, i trust this folder",
            "enter confirm",
            "esc skip",
        )
    )


def _is_genuine_pane_block(kind: str | None, recent_output: str | None) -> bool:
    """Classify a Herdr-blocked pane as a real block (vs. a spinner/status line).

    A pane is treated as genuinely blocked when Herdr reports a ``permission``
    status kind or its recent output contains at least one substantive non-spinner
    line (e.g. a permission prompt or ``[y/n]`` question). Pure spinner/status
    output returns ``False``. When no output is available (dry-run or read
    failure) we preserve the prior conservative behavior and return ``True``.
    """
    if str(kind or "").strip().lower() == "permission":
        return True
    recent = (recent_output or "").strip()
    if not recent:
        return True
    return bool(summarize_blocked_pane_output(recent, fallback=""))


def _review_fix_flags(
    prev_sha: str | None,
    cur_sha: str | None,
) -> tuple[bool | None, bool | None]:
    """Return ``(code_fix, process_fix)`` for a review verdict.

    ``code_fix`` is True when the candidate SHA changed since the prior
    submission (the builder actually changed code); ``process_fix`` is True when
    the SHA is unchanged (a checks/process-only re-submission). Both are None
    when there is no prior candidate to compare against (first submission).
    """
    prev = (prev_sha or "").strip().lower()
    cur = (cur_sha or "").strip().lower()
    if not prev or not cur:
        return None, None
    same = prev == cur
    return (not same), same


_VOLATILE_EXCERPT_RE = re.compile(
    r"(?:"
    r"[\u2801-\u28FF]+"
    r"|\b[57][hd]\s*(?:\[[▓░█▒■□=\-\s]{3,}\]\s*)?\d+%?"
    r"|\[[▓░█▒■□=\-\s]{3,}\]"
    r"|\b\d+k/\d+k\b"
    r"|Σ\s*\d+k\b"
    r"|↻\s*\d+[dhms]+(?:\d+[dhms]+)*"
    r"|\b\d+h\d+m\b|\b\d+m\d+s\b|\b\d+s\b"
    r")",
    re.IGNORECASE,
)


def _normalize_excerpt_for_hash(excerpt: str) -> str:
    cleaned = _VOLATILE_EXCERPT_RE.sub(" ", excerpt or "")
    return " ".join(cleaned.split())


_DECISION_OPTION_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:option\s+)?([1-9]|[A-D])[\)\.:]\s+(.+?)\s*$",
    re.IGNORECASE,
)
_DECISION_RECOMMENDED_RE = re.compile(r"^\s*recommended\s*:\s*(.+?)\s*$", re.IGNORECASE)


def normalize_decision_text(text: str | None) -> str:
    """Normalize literal escaped newlines (`\\n`) in alert/blocker bodies into real newlines."""
    if not text:
        return ""
    s = str(text)
    if "\\n" in s:
        s = s.replace("\\r\\n", "\n").replace("\\n", "\n")
    if "\\t" in s:
        s = s.replace("\\t", "  ")
    return s.strip()


def parse_decision_options(text: str | None) -> list[tuple[str, str]]:
    """Extract numbered or lettered decision options (e.g. `1) ...`, `Option 2: ...`) from an alert or blocker body."""
    cleaned = normalize_decision_text(text)
    if not cleaned:
        return []
    seen: set[str] = set()
    options: list[tuple[str, str]] = []
    for raw_line in cleaned.splitlines():
        m = _DECISION_OPTION_RE.match(raw_line)
        if not m:
            continue
        key = m.group(1).strip().upper()
        label = m.group(2).strip()
        if not label or key in seen:
            continue
        seen.add(key)
        options.append((key, label))
    return options


def extract_recommended_option(text: str | None) -> str:
    """Extract the `Recommended: ...` line (or `(Recommended)` option) from an alert body."""
    cleaned = normalize_decision_text(text)
    if not cleaned:
        return ""
    for raw_line in cleaned.splitlines():
        m = _DECISION_RECOMMENDED_RE.match(raw_line)
        if m:
            return m.group(1).strip()
    for key, label in parse_decision_options(cleaned):
        if "(recommended)" in label.lower():
            return f"Option {key}: {label}"
    return ""


PROACTIVE_DECISION_SOURCES: frozenset[str] = frozenset(
    {"proactive_notify", "proactive_timeout", "proactive", "proactive_proposal"}
)


def decision_target_agent(source: str | None, lane_id: str | None = None) -> str:
    """Return `'proactive'` for non-lane proactive triage alerts, else `'ceo'`."""
    if (lane_id or "").strip():
        return "ceo"
    if (source or "").strip().lower() in PROACTIVE_DECISION_SOURCES:
        return "proactive"
    return "ceo"


_BLOCKER_SENTINEL_VALUES: frozenset[str] = frozenset({"blocked", "needs_user", "needs_ceo", "await_intake"})
_BLOCKER_DELIVERY_NARRATIVE_STATUSES: frozenset[str] = frozenset(
    {"blocked", "failed", "error", "needs_user", "ci_failed", "ci_timeout"}
)
_BLOCKER_SHA_KEYS: tuple[str, ...] = (
    "sha",
    "head_sha",
    "commit_sha",
    "source_sha",
    "merge_commit_sha",
    "remote_sha",
    "base_sha",
)
_BLOCKER_DELIVERY_SHA_KEYS: tuple[str, ...] = (
    "source_sha",
    "commit_sha",
    "merge_commit_sha",
    "remote_sha",
)
_BLOCKER_NARRATIVE_SPECS: tuple[tuple[str, str], ...] = (
    ("decision", "Decision"),
    ("failure", "Failure"),
    ("reason", "Reason"),
    ("error", "Error"),
    ("summary", "Summary"),
    ("blocker_summary", "Summary"),
    ("detail", "Detail"),
    ("context", "Context"),
)
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_CARD_HEADER_RE = re.compile(
    r"^\s*(goal|stage|decision|failure|reason|error|summary|detail|context|pr|branch|sha|evidence|files changed|tests run|suggested action|options|recommended|risk|questions)\s*:\s*(.*)$",
    re.IGNORECASE,
)
_EVIDENCE_DICT_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-/ ]{1,40}$")


def _truncate_text(text: str, max_len: int) -> str:
    if max_len <= 0 or len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _short_sha_if_hex40(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if _HEX40_RE.match(s):
        return s[:12]
    return s


def _compact_evidence_value(
    value: Any,
    *,
    max_items: int = 6,
    max_item_len: int = 200,
    max_str_len: int = 800,
) -> str | list[str] | dict[str, str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = normalize_decision_text(value)
        if not cleaned:
            return None
        return _truncate_text(cleaned, max_str_len)
    if isinstance(value, list):
        items: list[str] = []
        for raw in value:
            if len(items) >= max_items:
                break
            if isinstance(raw, (dict, list)):
                s = json.dumps(raw, ensure_ascii=False, sort_keys=True)
            else:
                s = str(raw if raw is not None else "")
            cleaned = " ".join(normalize_decision_text(s).splitlines()).strip()
            if not cleaned:
                continue
            items.append(_truncate_text(cleaned, max_item_len))
        return items or None
    if isinstance(value, Mapping):
        out: dict[str, str] = {}
        for k, v in value.items():
            if len(out) >= max_items:
                break
            ks = str(k).strip()
            if not ks:
                continue
            if isinstance(v, (dict, list)):
                vs_raw = json.dumps(v, ensure_ascii=False, sort_keys=True)
            else:
                vs_raw = str(v if v is not None else "")
            vs = " ".join(normalize_decision_text(vs_raw).splitlines()).strip()
            if not vs:
                continue
            out[ks] = _truncate_text(vs, max_item_len)
        return out or None
    cleaned = normalize_decision_text(str(value))
    return _truncate_text(cleaned, max_str_len) if cleaned else None


def extract_blocker_card_fields(
    data: Mapping[str, Any] | None,
    *,
    fallback_branch: str | None = None,
    fallback_sha: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(data, Mapping):
        for key in ("goal", "stage", "pr_url", "branch", "suggested_action", "recommended", "risk"):
            raw = data.get(key)
            if raw is None or isinstance(raw, (dict, list, bool)):
                continue
            val = normalize_decision_text(str(raw))
            if val:
                out[key] = val
        for key in ("decision", "summary", "reason", "failure", "error", "detail", "context", "blocker_summary"):
            raw = data.get(key)
            if raw is None or isinstance(raw, (dict, list, bool)):
                continue
            val = normalize_decision_text(str(raw))
            if val and val.lower() not in _BLOCKER_SENTINEL_VALUES:
                out[key] = val
        for sha_key in _BLOCKER_SHA_KEYS:
            raw = data.get(sha_key)
            if raw is None or isinstance(raw, (dict, list, bool)):
                continue
            sha = _short_sha_if_hex40(raw)
            if sha:
                out["sha"] = sha
                break
        ev = _compact_evidence_value(data.get("evidence"))
        if ev:
            out["evidence"] = ev
        files = data.get("files_changed")
        if isinstance(files, list):
            cleaned_files = [str(x).strip() for x in files if str(x).strip()]
            if cleaned_files:
                out["files_changed"] = cleaned_files
        tests = data.get("tests_run")
        if isinstance(tests, list):
            cleaned_tests = [
                " ".join(normalize_decision_text(str(x)).splitlines()).strip()
                for x in tests
                if normalize_decision_text(str(x))
            ]
            if cleaned_tests:
                out["tests_run"] = cleaned_tests
        opts = data.get("options")
        if isinstance(opts, list):
            cleaned_opts = [
                normalize_decision_text(str(x))
                for x in opts
                if normalize_decision_text(str(x))
            ]
            if cleaned_opts:
                out["options"] = cleaned_opts
    if "branch" not in out:
        fb_branch = str(fallback_branch or "").strip()
        if fb_branch:
            out["branch"] = fb_branch
    if "sha" not in out:
        fb_sha = _short_sha_if_hex40(fallback_sha)
        if fb_sha:
            out["sha"] = fb_sha
    return out


def merge_blocker_card_fields(*sources: Mapping[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for key, val in src.items():
            if val is None or val == "" or val == [] or val == {}:
                continue
            if key not in merged:
                merged[key] = val
    return merged


def _format_evidence_block(value: Any) -> str:
    ev = _compact_evidence_value(value)
    if not ev:
        return ""
    if isinstance(ev, str):
        if "\n" not in ev and len(ev) <= 120:
            return f"Evidence: {ev}"
        return "Evidence:\n" + "\n".join(f"  {ln}" for ln in ev.splitlines())
    if isinstance(ev, list):
        return "Evidence:\n" + "\n".join(f"  - {item}" for item in ev)
    if isinstance(ev, Mapping):
        return "Evidence:\n" + "\n".join(f"  {k}: {v}" for k, v in ev.items())
    return f"Evidence: {ev}"


def format_blocker_decision_card(
    fields: Mapping[str, Any] | None,
    *,
    fallback_summary: str | None = None,
    extra_sections: Sequence[str] = (),
) -> str:
    data = fields if isinstance(fields, Mapping) else {}
    sections: list[str] = []

    head_lines: list[str] = []
    goal = normalize_decision_text(str(data.get("goal") or ""))
    if goal:
        head_lines.append(f"Goal: {goal}")
    stage = normalize_decision_text(str(data.get("stage") or ""))
    if stage:
        head_lines.append(f"Stage: {stage}")

    seen_narrative: set[str] = set()
    for key, label in _BLOCKER_NARRATIVE_SPECS:
        val = normalize_decision_text(str(data.get(key) or ""))
        if not val or val.lower() in _BLOCKER_SENTINEL_VALUES:
            continue
        norm_key = " ".join(val.split()).lower()
        if norm_key in seen_narrative:
            continue
        seen_narrative.add(norm_key)
        head_lines.append(f"{label}: {val}")

    fb = normalize_decision_text(fallback_summary or "")
    if fb and fb.lower() not in _BLOCKER_SENTINEL_VALUES:
        norm_fb = " ".join(fb.split()).lower()
        if norm_fb not in seen_narrative:
            seen_narrative.add(norm_fb)
            head_lines.append(f"Summary: {fb}")

    if head_lines:
        sections.append("\n".join(head_lines))

    ref_lines: list[str] = []
    pr_url = normalize_decision_text(str(data.get("pr_url") or ""))
    if pr_url:
        ref_lines.append(f"PR: {pr_url}")
    branch = normalize_decision_text(str(data.get("branch") or ""))
    if branch:
        ref_lines.append(f"Branch: {branch}")
    sha = _short_sha_if_hex40(data.get("sha"))
    if sha:
        ref_lines.append(f"SHA: {sha}")
    if ref_lines:
        sections.append("\n".join(ref_lines))

    ev_block = _format_evidence_block(data.get("evidence"))
    if ev_block:
        sections.append(ev_block)

    files = data.get("files_changed")
    if isinstance(files, list):
        clean_files = [str(x).strip() for x in files if str(x).strip()]
        if clean_files:
            file_lines = [f"  - {p}" for p in clean_files[:8]]
            if len(clean_files) > 8:
                file_lines.append(f"  (+{len(clean_files) - 8} more)")
            sections.append("Files changed:\n" + "\n".join(file_lines))

    tests = data.get("tests_run")
    if isinstance(tests, list):
        clean_tests = [
            " ".join(normalize_decision_text(str(x)).splitlines()).strip()
            for x in tests
            if normalize_decision_text(str(x))
        ]
        if clean_tests:
            test_lines = [f"  - {t}" for t in clean_tests[:6]]
            if len(clean_tests) > 6:
                test_lines.append(f"  (+{len(clean_tests) - 6} more)")
            sections.append("Tests run:\n" + "\n".join(test_lines))

    suggested = normalize_decision_text(str(data.get("suggested_action") or ""))
    if suggested:
        sections.append(f"Suggested action: {suggested}")

    for raw_sec in extra_sections:
        sec = normalize_decision_text(raw_sec)
        if not sec or sec.lower() in _BLOCKER_SENTINEL_VALUES:
            continue
        if sec not in "\n\n".join(sections):
            sections.append(sec)

    raw_opts = data.get("options")
    if isinstance(raw_opts, list) and raw_opts:
        opt_lines = [
            f"{i + 1}) {normalize_decision_text(str(o))}"
            for i, o in enumerate(raw_opts)
            if normalize_decision_text(str(o))
        ]
        if opt_lines:
            sections.append("Options:\n" + "\n".join(opt_lines))

    tail_lines: list[str] = []
    rec = normalize_decision_text(str(data.get("recommended") or ""))
    if rec:
        tail_lines.append(f"Recommended: {rec}")
    risk = normalize_decision_text(str(data.get("risk") or ""))
    if risk:
        tail_lines.append(f"Risk: {risk}")
    if tail_lines:
        sections.append("\n".join(tail_lines))

    return "\n\n".join(sections).strip()


def parse_blocker_card_fields(text: str | None) -> dict[str, Any]:
    cleaned = normalize_decision_text(text)
    if not cleaned:
        return {}
    out: dict[str, Any] = {}
    block_key: str | None = None
    block_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal block_key, block_lines
        if not block_key or not block_lines:
            block_key = None
            block_lines = []
            return
        if block_key == "evidence":
            if all(ln.startswith(("- ", "* ", "• ")) for ln in block_lines):
                out["evidence"] = [ln[2:].strip() for ln in block_lines if ln[2:].strip()]
            else:
                parsed_dict: dict[str, str] = {}
                all_kv = True
                for ln in block_lines:
                    if ":" not in ln or ln.startswith(("http://", "https://")):
                        all_kv = False
                        break
                    k, v = ln.split(":", 1)
                    ks = k.strip()
                    vs = v.strip()
                    if not ks or not vs or not _EVIDENCE_DICT_KEY_RE.match(ks):
                        all_kv = False
                        break
                    parsed_dict[ks] = vs
                out["evidence"] = parsed_dict if (all_kv and parsed_dict) else "\n".join(block_lines)
        elif block_key in ("files_changed", "tests_run"):
            items = [
                (ln[2:].strip() if ln.startswith(("- ", "* ", "• ")) else ln.strip())
                for ln in block_lines
            ]
            items = [it for it in items if it and not (it.startswith("(+") and it.endswith(" more)"))]
            if items:
                out[block_key] = items
        block_key = None
        block_lines = []

    for raw_line in cleaned.splitlines():
        if not raw_line.strip():
            _flush_block()
            continue
        m = _CARD_HEADER_RE.match(raw_line)
        if m and not raw_line.startswith((" ", "\t")):
            _flush_block()
            hdr = m.group(1).strip().lower()
            val = m.group(2).strip()
            if hdr == "evidence":
                if val:
                    out["evidence"] = val
                else:
                    block_key = "evidence"
            elif hdr == "files changed":
                block_key = "files_changed"
            elif hdr == "tests run":
                block_key = "tests_run"
            elif hdr == "pr" and val:
                out["pr_url"] = val
            elif hdr == "sha" and val:
                out["sha"] = _short_sha_if_hex40(val)
            elif hdr == "suggested action" and val:
                out["suggested_action"] = val
            elif hdr in ("goal", "stage", "branch", "risk", "recommended") and val:
                out[hdr] = val
            continue
        if block_key is not None:
            if raw_line.startswith((" ", "\t")) or raw_line.lstrip().startswith(("- ", "* ", "• ")):
                stripped = raw_line.strip()
                if stripped:
                    block_lines.append(stripped)
            else:
                _flush_block()
    _flush_block()
    return out


def _read_delivery_blocker_fields(fdir: Path) -> dict[str, Any]:
    deliv = read_json(fdir / "delivery.json")
    if not isinstance(deliv, dict):
        return {}
    out: dict[str, Any] = {}
    pr_url = normalize_decision_text(str(deliv.get("pr_url") or ""))
    if pr_url:
        out["pr_url"] = pr_url
    branch = normalize_decision_text(str(deliv.get("branch") or ""))
    if branch:
        out["branch"] = branch
    for sha_key in _BLOCKER_DELIVERY_SHA_KEYS:
        sha = _short_sha_if_hex40(deliv.get(sha_key))
        if sha:
            out["sha"] = sha
            break
    status = str(deliv.get("status") or "").lower()
    if status in _BLOCKER_DELIVERY_NARRATIVE_STATUSES:
        for key in ("summary", "reason", "error", "detail"):
            raw = deliv.get(key)
            if raw is None or isinstance(raw, (dict, list, bool)):
                continue
            val = normalize_decision_text(str(raw))
            if val and val.lower() not in _BLOCKER_SENTINEL_VALUES:
                out[key] = val
        raw_blk = deliv.get("blocker")
        if raw_blk is not None and not isinstance(raw_blk, (dict, list, bool)):
            val = normalize_decision_text(str(raw_blk))
            if val and val.lower() not in _BLOCKER_SENTINEL_VALUES and "failure" not in out:
                out["failure"] = val
    return out


def _read_lane_extra_sections(worktree_path: str | Path | None) -> list[str]:
    if not worktree_path:
        return []
    fdir = Path(worktree_path) / FACTORY_DIR_NAME
    if not fdir.is_dir():
        return []
    out: list[str] = []
    for fname in ("blocker.md", "intake_questions.md"):
        p = fdir / fname
        try:
            if p.exists():
                txt = normalize_decision_text(p.read_text(encoding="utf-8", errors="replace")[:1200])
                if txt and txt.lower() not in _BLOCKER_SENTINEL_VALUES:
                    out.append(txt)
        except Exception:
            pass
    iq = read_json(fdir / "intake_questions.json")
    if isinstance(iq, dict) and isinstance(iq.get("questions"), list) and iq["questions"]:
        q_lines = [f"{i + 1}) {normalize_decision_text(str(q))}" for i, q in enumerate(iq["questions"]) if normalize_decision_text(str(q))]
        if q_lines:
            out.append("Questions:\n" + "\n".join(q_lines))
    return out


def read_lane_blocker_fields(
    worktree_path: str | Path | None,
    *,
    fallback_summary: str | None = None,
    branch: str | None = None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    blk_fields: dict[str, Any] = {}
    deliv_fields: dict[str, Any] = {}
    if worktree_path:
        fdir = Path(worktree_path) / FACTORY_DIR_NAME
        if fdir.is_dir():
            blk = read_json(fdir / "blocker.json")
            if isinstance(blk, dict):
                blk_fields = extract_blocker_card_fields(blk)
            deliv_fields = _read_delivery_blocker_fields(fdir)
    fb_fields: dict[str, Any] = {}
    fb = normalize_decision_text(fallback_summary or "")
    if fb and fb.lower() not in _BLOCKER_SENTINEL_VALUES:
        fb_fields["summary"] = fb
    if branch and str(branch).strip():
        fb_fields["branch"] = str(branch).strip()
    fb_sha = _short_sha_if_hex40(base_sha)
    if fb_sha:
        fb_fields["sha"] = fb_sha
    return merge_blocker_card_fields(blk_fields, deliv_fields, fb_fields)


def read_lane_blocker_context(
    worktree_path: str | Path | None,
    *,
    fallback_summary: str | None = None,
    extra: Mapping[str, Any] | None = None,
    branch: str | None = None,
    base_sha: str | None = None,
) -> str:
    """Assemble human-readable blocker context and options from a local lane worktree."""
    extra_fields = extract_blocker_card_fields(extra) if isinstance(extra, Mapping) else {}
    disk_fields = read_lane_blocker_fields(
        worktree_path,
        fallback_summary=fallback_summary,
        branch=branch,
        base_sha=base_sha,
    )
    merged = merge_blocker_card_fields(extra_fields, disk_fields)
    extra_sections = _read_lane_extra_sections(worktree_path)
    return format_blocker_decision_card(
        merged,
        fallback_summary=fallback_summary,
        extra_sections=extra_sections,
    )


def _excerpt_hash(excerpt: str) -> str:
    normalized = _normalize_excerpt_for_hash(excerpt)
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]


ARCHIVE_ARTIFACT_NAMES: tuple[str, ...] = (
    "review.md",
    "review.prev.md",
    "blocker.json",
    "preflight.json",
    "checks.json",
)


def _archive_lane_artifacts(fdir: Path, lane_id: str) -> str | None:
    """Copy audit-relevant lane artifacts to the factory state archive.

    Returns the archive directory when at least one artifact was archived, else
    ``None``. Used before worktree removal so defect/review text survives
    cleanup for KPI and advisor telemetry.
    """
    if not fdir.is_dir():
        return None
    state_root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    archive_dir = state_root / "factory" / "archive" / lane_id
    archived: list[str] = []
    for name in ARCHIVE_ARTIFACT_NAMES:
        src = fdir / name
        if not src.is_file():
            continue
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, archive_dir / name)
            archived.append(name)
        except OSError:
            continue
    return str(archive_dir) if archived else None


def _expand_rules(rules: list[str], mapping: dict[str, str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in rules:
        if not isinstance(raw, str) or not raw.strip():
            continue
        rendered = raw
        for key, val in mapping.items():
            rendered = rendered.replace("{" + key + "}", val)
        if rendered not in seen:
            seen.add(rendered)
            out.append(rendered)
    return out


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip()).strip("-").lower()
    return cleaned[:24] or "task"


def _make_lane_id(repo_name: str, issue_id: str) -> str:
    r = _slug(repo_name)
    i = _slug(issue_id)
    if i == r or i.startswith(f"{r}-"):
        return i
    return f"{r}-{i}"


def _is_resumable_lane(lane: LaneRecord) -> bool:
    if lane.status == "CLEANED":
        return False
    if lane.status == "CANCELLED":
        return bool(lane.worktree_path) and Path(lane.worktree_path).exists()
    return True


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    if not repo_root.is_dir():
        return False
    proc = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


_FACTORY_BRANCH_HINT_RE = re.compile(
    r"^\s*(?:[-*]\s+)?`?factory_branch:\s*`?([^\s`]+)`?",
    re.IGNORECASE | re.MULTILINE,
)
_PORTFOLIO_SYNC_BRANCH_RE = re.compile(
    r"\b(portfolio-sync/\d{4}-\d{2}-\d{2}(?:-[A-Za-z0-9._-]+)?)\b"
)
_PORTFOLIO_SYNC_TITLE_DATE_RE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)")
_MERGE_MODE_REVIEW_PR_RE = re.compile(
    r"\bmerge_mode:\s*`?review_pr`?(?=$|[\s.,;:)`'\"])",
    re.IGNORECASE,
)


def extract_requested_branch_hint(
    *,
    title: str = "",
    body: str = "",
    labels: Sequence[str] = (),
    base_branch: str = "main",
) -> str | None:
    candidate = ""
    match = _FACTORY_BRANCH_HINT_RE.search(body or "")
    if match:
        candidate = match.group(1).strip()
    if not candidate:
        norm_labels = {str(lbl or "").strip().lower() for lbl in (labels or ())}
        is_portfolio_sync = "portfolio-sync" in norm_labels or (
            title or ""
        ).strip().lower().startswith("portfolio-sync:")
        if is_portfolio_sync:
            body_match = _PORTFOLIO_SYNC_BRANCH_RE.search(body or "")
            if body_match:
                candidate = body_match.group(1).strip()
            else:
                date_match = _PORTFOLIO_SYNC_TITLE_DATE_RE.search(title or "")
                if date_match:
                    candidate = f"portfolio-sync/{date_match.group(1)}"
    if not candidate:
        return None
    try:
        return validate_feature_branch_name(candidate, base_branch=base_branch)
    except ValueError:
        return None


def extract_merge_mode_hint(*, body: str = "", labels: Sequence[str] = ()) -> str | None:
    if _MERGE_MODE_REVIEW_PR_RE.search(body or ""):
        return "review_pr"
    return None


def _allocate_lane_branch(
    repo_root: Path,
    issue_id: str,
    *,
    attempt: int = 1,
    branch_override: str | None = None,
    base_branch: str = "main",
) -> str:
    if branch_override is not None and str(branch_override).strip():
        target_base = validate_feature_branch_name(branch_override, base_branch=base_branch)
    else:
        target_base = f"factory/{_slug(issue_id)}"
    n = max(1, int(attempt))
    while True:
        candidate = target_base if n == 1 else f"{target_base}-{n}"
        if not _git_ref_exists(repo_root, f"refs/heads/{candidate}") and not _git_ref_exists(
            repo_root, f"refs/remotes/origin/{candidate}"
        ):
            return candidate
        n += 1


def _agent_name(prefix: str, lane_id: str) -> str:
    return format_agent_name(prefix, lane_id)


def _lane_prompt_target(lane: LaneRecord, role_or_name: str) -> str:
    if role_or_name == "orch" or role_or_name.startswith("orch-"):
        return lane.orch_pane or role_or_name
    if role_or_name == "brain" or role_or_name.startswith("brain-"):
        return lane.brain_pane or role_or_name
    if role_or_name == "build" or role_or_name.startswith("build-"):
        return lane.build_pane or role_or_name
    return role_or_name


def _git_output(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _append_corrupted_python_hook_hint(repo_root: Path, message: str) -> str:
    """Append an actionable hint when a Python git hook contains BEADS INTEGRATION."""
    try:
        hooks = inspect_beads_python_hooks(repo_root)
    except Exception:
        return message
    corrupted = hooks.get("corrupted_python_hooks") or []
    if not corrupted:
        return message
    names = ", ".join(str(item.get("name", "")) for item in corrupted if item.get("name"))
    dirs = sorted({str(item.get("directory", "")) for item in corrupted if item.get("directory")})
    dir_summary = ", ".join(dirs) if dirs else str(repo_root)
    suffix = (
        f" Detected Python git hook(s) with appended POSIX shell '# --- BEGIN BEADS INTEGRATION' block "
        f"in {dir_summary}: {names}. Run 'factory-ctl bead doctor --repo {repo_root}' for details."
    )
    return f"{message}{suffix}"


def _resolve_spawn_base_with_retry(
    repo_root: Path,
    default_branch: str,
    *,
    remote: str = "origin",
    fetch_timeout: float = DEFAULT_GIT_FETCH_TIMEOUT_S,
    retry_attempts: int = DEFAULT_GIT_RETRY_ATTEMPTS,
    retry_backoff_s: float = DEFAULT_GIT_RETRY_BACKOFF_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SpawnBaseResolution:
    """Resolve origin/<default_branch>, retrying once on transient git transport errors."""
    max_attempts = max(1, int(retry_attempts))
    delay = max(0.0, float(retry_backoff_s))
    res = resolve_origin_base(
        repo_root,
        default_branch,
        remote=remote,
        fetch_timeout=fetch_timeout,
    )
    for _ in range(1, max_attempts):
        if not (
            res.fetch_attempted
            and res.fetch_ok is False
            and is_transient_git_transport_error(res.fetch_error)
        ):
            break
        if delay > 0:
            sleep_fn(delay)
        res = resolve_origin_base(
            repo_root,
            default_branch,
            remote=remote,
            fetch_timeout=fetch_timeout,
        )
    return res


def _resolve_spawn_base(
    repo_root: Path,
    default_branch: str,
    *,
    remote: str = "origin",
    fetch_timeout: float = DEFAULT_GIT_FETCH_TIMEOUT_S,
    retry_attempts: int = DEFAULT_GIT_RETRY_ATTEMPTS,
    retry_backoff_s: float = DEFAULT_GIT_RETRY_BACKOFF_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """Fetch origin/<default_branch> and return (base_ref, base_sha), falling back locally if offline."""
    res = _resolve_spawn_base_with_retry(
        repo_root,
        default_branch,
        remote=remote,
        fetch_timeout=fetch_timeout,
        retry_attempts=retry_attempts,
        retry_backoff_s=retry_backoff_s,
        sleep_fn=sleep_fn,
    )
    return (res.base_ref, res.base_sha)


def _probe_beads_issue(repo_root: Path, issue_id: str) -> tuple[dict[str, Any], str | None, bool]:
    try:
        proc = _run_bd_readonly(
            repo_root,
            ["show", issue_id, "--json"],
            timeout=20.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {}, str(exc), False
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd show exited with code {proc.returncode}").strip()
        return {}, err, is_missing_issue_error(err, issue_id)
    if not proc.stdout.strip():
        return {}, f"Issue {issue_id} not found", True
    parsed = _extract_json(proc.stdout)
    if parsed is None:
        return {}, "malformed JSON from bd show", False
    extracted = _extract_single_issue_dict(parsed)
    if not isinstance(extracted, dict):
        return {}, f"Issue {issue_id} not found", True
    return extracted, None, False


def _read_beads_issue(repo_root: Path, issue_id: str) -> dict[str, Any]:
    issue, _err, _is_missing = _probe_beads_issue(repo_root, issue_id)
    return issue


def _find_existing_worktree(repo_root: Path, issue_id: str) -> tuple[Path, str] | None:
    """Find an existing live linked worktree matching this issue's branch."""
    proc = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    slug = _slug(issue_id)
    want_branches = {
        f"factory/{slug}",
        f"factory/{issue_id}",
        f"task/{issue_id}",
        f"task/{slug}",
    }
    root_resolved = repo_root.resolve()
    cur_path: Path | None = None
    cur_branch: str | None = None
    prunable = False
    entries: list[tuple[Path, str, bool]] = []
    for raw in proc.stdout.splitlines() + [""]:
        line = raw.strip()
        if not line:
            if cur_path and cur_branch:
                entries.append((cur_path, cur_branch, prunable))
            cur_path, cur_branch, prunable = None, None, False
            continue
        if line.startswith("worktree "):
            cur_path = Path(line[9:].strip()).resolve()
        elif line.startswith("branch refs/heads/"):
            cur_branch = line[len("branch refs/heads/") :].strip()
        elif line.startswith("prunable"):
            prunable = True
    for wt_path, branch, is_prunable in entries:
        if is_prunable or wt_path == root_resolved or not wt_path.exists():
            continue
        if branch in want_branches:
            return wt_path, branch
    return None


def _extract_pane_id(payload: dict[str, Any]) -> str | None:
    res = payload.get("result", payload)
    if not isinstance(res, dict):
        return None
    for key in ("pane", "root_pane"):
        node = res.get(key)
        if isinstance(node, dict) and node.get("pane_id"):
            return str(node["pane_id"])
    if res.get("pane_id"):
        return str(res["pane_id"])
    return None


def _extract_workspace_id(payload: dict[str, Any]) -> str | None:
    res = payload.get("result", payload)
    if not isinstance(res, dict):
        return None
    ws = res.get("workspace")
    if isinstance(ws, dict) and ws.get("workspace_id"):
        return str(ws["workspace_id"])
    if res.get("workspace_id"):
        return str(res["workspace_id"])
    return None


def _checks_digest(checks: list[Any]) -> str:
    raw = json.dumps(checks, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _review_nudge_files(fdir: Path) -> str:
    refs = [fdir / name for name in ("preflight.json", "plan.md", "checks.json", "diff.patch")]
    if (fdir / "adversarial.md").is_file():
        refs.append(fdir / "adversarial.md")
    return " ".join(str(ref) for ref in refs)


def _repair_nudge_files(fdir: Path) -> str:
    refs = [fdir / name for name in ("plan.md", "review.md", "checks.json")]
    if (fdir / "adversarial.md").is_file():
        refs.append(fdir / "adversarial.md")
    return " ".join(str(ref) for ref in refs)


def _lane_metadata_dirs(repo_root: str | Path | None) -> list[str]:
    if not repo_root:
        return []
    root = Path(repo_root).expanduser().resolve()
    dirs: list[str] = []
    for name in (".git", ".beads"):
        candidate = root / name
        if candidate.is_dir():
            text = str(candidate)
            if text not in dirs:
                dirs.append(text)
    return dirs


def _lane_add_dir_args(repo_root: str | Path | None) -> list[str]:
    args: list[str] = []
    for directory in _lane_metadata_dirs(repo_root):
        args.extend(["--add-dir", directory])
    return args


def _agy_pane_log_path(label: str, *, agy_home: Path | None = None) -> Path:
    base = (
        agy_home
        if agy_home is not None
        else Path(os.environ.get("AGY_HOME") or (Path.home() / ".gemini" / "antigravity-cli"))
    )
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(label or "pane").strip().lower()).strip("-")[:48] or "pane"
    return base / "log" / f"cli-factory-{slug}-{time.strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:8]}.log"


def _build_agy_pane_args(
    *,
    model: str,
    effort: str,
    settings_path: Path | str,
    add_dir_args: Sequence[str] = (),
    log_file: Path | str | None = None,
) -> list[str]:
    args = [
        *agy_model_args(model, effort),
        "--mode",
        "auto",
        "--sandbox",
        "--no-server",
        "--settings",
        str(settings_path),
        *add_dir_args,
    ]
    if log_file is not None and str(log_file).strip():
        args.extend(["--log-file", str(log_file).strip()])
    return args


def _cleanup_factory_dir_preserving_tracked(wt: Path, lane_id: str) -> None:
    """Archive `.factory` artifacts and remove untracked files while preserving/restoring git-tracked `.factory/*` paths."""
    fdir = wt / FACTORY_DIR_NAME
    if fdir.exists():
        _archive_lane_artifacts(fdir, lane_id)
    ls_proc = subprocess.run(
        ["git", "-C", str(wt), "ls-files", "-z", "--", FACTORY_DIR_NAME],
        capture_output=True,
        text=False,
        check=False,
    )
    tracked: list[str] = []
    if ls_proc.returncode == 0 and ls_proc.stdout:
        for raw in ls_proc.stdout.split(b"\x00"):
            rel = raw.decode("utf-8", errors="replace").strip()
            if rel.startswith("./"):
                rel = rel[2:]
            if rel:
                tracked.append(Path(rel).as_posix())
    if not tracked:
        if fdir.exists():
            shutil.rmtree(fdir)
        return

    tracked_set = set(tracked)
    if fdir.exists():
        for root_str, dirnames, filenames in os.walk(fdir, topdown=False, followlinks=False):
            root_path = Path(root_str)
            for fname in filenames:
                fpath = root_path / fname
                if fpath.relative_to(wt).as_posix() not in tracked_set:
                    fpath.unlink(missing_ok=True)
            for dname in dirnames:
                dpath = root_path / dname
                if dpath.is_symlink():
                    if dpath.relative_to(wt).as_posix() not in tracked_set:
                        dpath.unlink(missing_ok=True)
                elif dpath.is_dir() and not any(dpath.iterdir()):
                    dpath.rmdir()
        if fdir.is_dir() and not any(fdir.iterdir()):
            fdir.rmdir()

    missing = [rel for rel in tracked if not (wt / rel).exists() and not (wt / rel).is_symlink()]
    if missing:
        subprocess.run(
            ["git", "-C", str(wt), "checkout", "--", *missing],
            capture_output=True,
            text=True,
            check=False,
        )


class FactoryController:
    def __init__(
        self,
        *,
        ledger: FactoryLedger | None = None,
        herdr: HerdrClient | None = None,
        jev: FactoryJevRouter | None = None,
        pi_team: PiTeamRunAdapter | None = None,
        prompts_dir: Path | None = None,
        max_lanes: int | None = None,
        max_held_lanes: int | None = None,
        dry_run: bool = False,
        cleanup_auditor: Callable[..., dict[str, Any]] | None = None,
        experiments_config_path: Path | None = None,
        agy_brain_dir: Path | None = None,
        release_watcher: ReleaseWatcher | None = None,
        ci_log_collector: Callable[..., dict[str, Any]] | None = None,
        fleet_config: FleetConfig | None = None,
        proactive_config: ProactiveConfig | None = None,
        kube_watch_config: KubeWatchConfig | None = None,
        kube_watcher: KubeWatcher | None = None,
        agy_watch_config: AgyWatchConfig | None = None,
        agy_watcher: AgyWatcher | None = None,
        jev_watch_config: JevWatchConfig | None = None,
        jev_watcher: JevWatcher | None = None,
        thinker_watch_config: ThinkerWatchConfig | None = None,
        thinker_watcher: ThinkerWatcher | None = None,
        niche_researcher_config: NicheResearcherConfig | None = None,
        niche_researcher: NicheResearcher | None = None,
        dispatcher_config: DispatcherConfig | None = None,
        auto_dispatcher: AutoDispatcher | None = None,
        flash_router: FlashRouter | None = None,
        async_slow_watchers: bool = False,
    ) -> None:
        self.ledger = ledger or FactoryLedger()
        self.herdr = herdr or HerdrClient(dry_run=dry_run)
        self.jev = jev or FactoryJevRouter()
        self.pi_team = pi_team or PiTeamRunAdapter()
        self.prompts_dir = prompts_dir or PROMPTS_DIR
        self.dry_run = dry_run
        self.cleanup_auditor = cleanup_auditor or run_cleanup_audit
        self._explicit_flash_router = flash_router
        self._lazy_flash_router: FlashRouter | None = None
        self.experiments_config_path = experiments_config_path
        self.agy_brain_dir = agy_brain_dir
        self.ci_log_collector = ci_log_collector
        self._explicit_fleet_config = fleet_config
        self._explicit_max_lanes = max_lanes
        self._explicit_max_held_lanes = max_held_lanes
        self.fleet_config = fleet_config or load_fleet_config()
        self.max_lanes = resolve_max_lanes(max_lanes, fleet_config=self.fleet_config)
        self.max_held_lanes = resolve_max_held_lanes(
            max_held_lanes,
            fleet_config=self.fleet_config,
            max_lanes=self.max_lanes,
        )
        self._explicit_proactive_config = proactive_config
        self.proactive_config = proactive_config or load_proactive_config()
        self._explicit_kube_watch_config = kube_watch_config
        self.kube_watch_config = kube_watch_config or load_kube_watch_config()
        self.kube_watcher = kube_watcher or KubeWatcher(
            self.ledger,
            jev_router=self.jev,
            flash_router=flash_router,
            notify_human_fn=self._notify_kube_escalation,
        )
        self._explicit_agy_watch_config = agy_watch_config
        self.agy_watch_config = agy_watch_config or load_agy_watch_config()
        self._cached_agy_version: str = ""
        self._cached_agy_version_at: float = 0.0
        self.agy_watcher = agy_watcher or AgyWatcher(
            self.ledger,
            host_name=self.fleet_config.resolved_host_name(),
            remote_hosts_fn=self._agy_watch_remote_hosts,
            remote_smoke_fn=self._agy_watch_remote_smoke,
            startup_errors_fn=self._agy_watch_startup_errors,
        )
        self._agy_watch_thread: threading.Thread | None = None
        self._explicit_jev_watch_config = jev_watch_config
        self.jev_watch_config = jev_watch_config or load_jev_watch_config()
        self.jev_watcher = jev_watcher or JevWatcher(
            self.ledger,
            config=jev_watch_config,
        )
        self._jev_watch_thread: threading.Thread | None = None
        self._explicit_thinker_watch_config = thinker_watch_config
        self.thinker_watch_config = thinker_watch_config or load_thinker_watch_config()
        self.thinker_watcher = thinker_watcher or ThinkerWatcher(
            self.ledger,
            jev_router=self.jev,
            flash_router=flash_router,
            fleet_snapshots_fn=self._get_fleet_snapshots_for_thinker,
        )
        self._thinker_watch_thread: threading.Thread | None = None
        self._explicit_niche_researcher_config = niche_researcher_config
        self.niche_researcher_config = niche_researcher_config or load_niche_researcher_config()
        self.niche_researcher = niche_researcher or NicheResearcher(self.ledger)
        self._niche_researcher_thread: threading.Thread | None = None
        self._explicit_dispatcher_config = dispatcher_config
        self.dispatcher_config = dispatcher_config or load_dispatcher_config()
        self.auto_dispatcher = auto_dispatcher or AutoDispatcher(
            self.ledger,
            config=dispatcher_config,
            proactive_config=proactive_config,
            fleet_snapshots_fn=lambda: list(self._fleet_snapshots),
            resolve_base_fn=_resolve_spawn_base_with_retry,
            spawn_fn=lambda repo_root, issue_id, title="", body="", labels=(): self.spawn(
                repo_root,
                issue_id,
                title=title,
                body=body,
                labels=labels,
                focus=False,
                attach_herdr_if_reachable=True,
            ),
            remote_spawn_fn=self._spawn_remote_for_dispatcher,
            advance_lane_fn=self.advance_lane,
            notify_fn=lambda title, body="", sound="error": self.herdr.notification_show(
                title,
                body=body,
                sound=sound,
            ),
            thinker_sync_fn=self.thinker_watcher.sync_dispatch_progress,
            max_host_lanes=self.max_lanes,
            max_held_lanes=self.max_held_lanes,
            dry_run=dry_run,
        )
        self._dispatcher_thread: threading.Thread | None = None
        self._dispatcher_last_tick: float = 0.0
        self.async_slow_watchers: bool = bool(async_slow_watchers)
        self._wiki_hub_thread: threading.Thread | None = None
        self._git_freshness_thread: threading.Thread | None = None
        self._git_freshness_last_check: float = 0.0
        self._git_freshness_init_monotonic: float = time.monotonic()
        self._boot_detected_mono: float | None = None
        self._git_freshness_offline_streaks: dict[str, int] = {}
        self._kube_watch_thread: threading.Thread | None = None
        self._proactive_thread: threading.Thread | None = None
        self._watcher_state_lock = threading.Lock()
        self._last_watcher_errors: dict[str, dict[str, Any]] = {}
        self.releases = release_watcher or ReleaseWatcher(
            self.ledger,
            herdr=self.herdr,
            dry_run=dry_run,
        )
        self._sidebar_meta_cache: dict[str, tuple[str, str, float]] = {}
        self._lane_idle_since: dict[str, tuple[float, float]] = {}
        self._done_idle_since: dict[str, tuple[str, float]] = {}
        self._lane_intake_seen_working: set[str] = set()
        self._lane_plan_brain_seen_working: set[str] = set()
        self._lane_intake_idle_since: dict[str, tuple[float, float]] = {}
        self._lane_last_intake_status: dict[str, str] = {}
        self._pane_blocked_details: dict[str, tuple[str | None, str | None]] = {}
        self._lane_watchdog_extensions: dict[str, tuple[float, int]] = {}
        self._lane_progress_extensions: dict[str, tuple[float, int, float]] = {}
        self._ceo_blocked_notified: bool = False
        self._ceo_blocked_is_permission: bool = False
        self._ceo_pane_id: str | None = None
        self._proactive_blocked_notified: bool = False
        self._deployments_auto_opened: bool = False
        self._proactive_blocked_is_permission: bool = False
        self._proactive_pane_id: str | None = None
        self._proactive_live_status: str | None = None
        self._last_ceo_status: str | None = None
        self._last_startup_bootstrap_pending: set[str] = set()
        self._last_startup_blocked_reasons: dict[str, str] = {}
        self._startup_auto_mode_missing_since: dict[tuple[str, str], float] = {}
        self._startup_bootstrap_unhealthy_since: dict[tuple[str, str], float] = {}
        self._pane_transient_error_last_probe: dict[tuple[str, ...], float] = {}
        self._singleton_agy_error_state: dict[str, dict[str, Any]] = {}
        self._ceo_settled_at: float | None = None
        self._ignore_next_ceo_reply_clear: bool = False
        self._last_consumed_ceo_prompt_id: int = self._load_latest_ceo_prompt_event_id()
        self._pending_ceo_session_replay: tuple[str, str] | None = None
        self._fleet_last_poll: float = 0.0
        self._fleet_snapshots: list[RemoteHostSnapshot] = []
        self._wiki_last_sync: float = 0.0
        self._wiki_last_relay: float = 0.0
        self._relayed_fleet_wake_keys: set[str] = self._load_relayed_fleet_wake_keys()
        self._last_ceo_session_epoch_ts: float = self._load_last_ceo_session_epoch_ts()
        self._fleet_revive_cooldown: dict[str, float] = {}
        self._fleet_last_ok: dict[str, bool] = {}
        self._fleet_dotfiles_sync_cooldown: dict[str, float] = {}
        self._fleet_dotfiles_sync_threads: dict[str, threading.Thread] = {}
        self._fleet_auto_deploy_cooldown: dict[str, float] = {}
        self._proactive_last_tick: float = 0.0
        self._proactive_beads_sync_lock = threading.Lock()
        self._proactive_last_beads_sync: float = 0.0
        self._last_collected_agents: list[dict[str, Any]] = []
        self._session_label_cache: dict[str, str] = {}
        self._session_probe_ts: dict[str, float] = {}
        self._restore_attempts: dict[str, tuple[float, int]] = {}
        self._hq_rotate_last_check: float = 0.0
        self._hq_rotate_last_attempt: dict[str, float] = {}
        self._singleton_last_prompt_at: dict[str, float] = {}
        self._ceo_inbox: dict[str, dict[str, Any]] = {}
        self._proactive_inbox: dict[str, dict[str, Any]] = {}
        self._lane_rewake_cooldown: dict[tuple[str, str, str], float] = {}
        self._in_process_all: bool = False
        self._ceo_dispatched_this_tick: bool = False
        self._worker_pending_relay_ts: dict[str, float] = {}
        self._worker_stale_retry_ts: dict[str, float] = {}
        self._fleet_poll_thread: threading.Thread | None = None
        self._fleet_poll_result: list[RemoteHostSnapshot] | None = None
        self._fleet_poll_lock = threading.Lock()

    def _load_permissions_template(self) -> dict[str, Any]:
        config_dir = self.prompts_dir.parent
        merged: dict[str, Any] = {
            "ceo": {"allow": [], "ask": [], "deny": []},
            "lane": {"allow": [], "ask": [], "deny": []},
            "repos": {},
        }
        for filename in ("permissions.json", "permissions.local.json"):
            data = read_json(config_dir / filename)
            if not isinstance(data, dict):
                continue
            for section in ("ceo", "lane"):
                sec = data.get(section)
                if isinstance(sec, dict):
                    for bucket in ("allow", "ask", "deny"):
                        items = sec.get(bucket)
                        if isinstance(items, list):
                            merged[section][bucket].extend(items)
            repos = data.get("repos")
            if isinstance(repos, dict):
                for rname, rcfg in repos.items():
                    if not isinstance(rcfg, dict):
                        continue
                    dst = merged["repos"].setdefault(str(rname), {"allow": [], "ask": [], "deny": []})
                    for bucket in ("allow", "ask", "deny"):
                        items = rcfg.get(bucket)
                        if isinstance(items, list):
                            dst[bucket].extend(items)
        return merged

    def _ensure_hq_role_persistence(self, hq_dir: Path) -> None:
        """Write persistent AGENTS.md and post-/compact PreInvocation hook for HQ/Proactive."""
        try:
            hq_dir.mkdir(parents=True, exist_ok=True)
            prompts_dir = self.prompts_dir.resolve()
            agents_md = (
                "# Factory HQ & Proactive Runtime Rules\n\n"
                "- On session start or immediately after `/compact`, read your exact role prompt:\n"
                f"  - `factory-hq` (`ceo`): `{prompts_dir / 'ceo.md'}`\n"
                f"  - `factory-proactive` (`proactive`): `{prompts_dir / 'proactive.md'}`\n"
                "- Keep all `run_command` calls single and prefix-matchable: NEVER use `&&`, `||`, `;`, "
                "pipes `|` (except pre-approved `jq`), `sed`, `$(...)`, `ssh`, `python3`, or `python`.\n"
                "- Run host-state CLIs (`factory-ctl`, `bd`, `hc`) with `BypassSandbox: true` on the first try.\n"
                "- For repo/file inspection, use `factory-ctl bead inspect`, `read_file`, single "
                "`git -C <repo> grep|show|log|status|diff` commands, or `invoke_subagent` (`TypeName: \"research\"`).\n"
            )
            agents_path = hq_dir / "AGENTS.md"
            if not agents_path.is_file() or agents_path.read_text(encoding="utf-8", errors="replace") != agents_md:
                agents_path.write_text(agents_md, encoding="utf-8")

            hook_script = (prompts_dir.parent / "hooks" / "hq_role_guard.py").resolve()
            if hook_script.is_file():
                hooks_payload = {
                    "hq-role-guard": {
                        "PreInvocation": [
                            {
                                "type": "command",
                                "command": f"python3 {shlex.quote(str(hook_script))}",
                                "timeout": 5,
                            }
                        ]
                    }
                }
                hooks_path = hq_dir / ".agents" / "hooks.json"
                hooks_path.parent.mkdir(parents=True, exist_ok=True)
                rendered = json.dumps(hooks_payload, indent=2, sort_keys=True) + "\n"
                if not hooks_path.is_file() or hooks_path.read_text(encoding="utf-8", errors="replace") != rendered:
                    hooks_path.write_text(rendered, encoding="utf-8")
        except OSError:
            pass

    def _write_ceo_settings(self, hq_dir: Path) -> Path:
        home = Path.home()
        worktrees_dir = home / ".herdr/worktrees"
        config_dir = self.prompts_dir.parent
        wiki_dir = load_wiki_config().wiki_dir
        mapping = {
            "home": str(home),
            "hq_dir": str(hq_dir),
            "worktrees_dir": str(worktrees_dir),
            "config_dir": str(config_dir),
            "wiki_dir": str(wiki_dir),
        }
        tpl = self._load_permissions_template()["ceo"]
        allow_rules = tpl["allow"] or [
            "read_file({worktrees_dir})",
            "read_file({config_dir})",
            "read_file({hq_dir})",
            "read_file({home}/code)",
            "read_file({home}/dotfiles)",
            "read_file({wiki_dir})",
            "command(herdr agent list)",
            "command(herdr agent get)",
            "command(herdr agent read)",
            "command(herdr agent prompt)",
            "command(herdr workspace list)",
            "command(herdr workspace get)",
            "command(herdr space list)",
            "command(herdr space get)",
            "command(herdr worktree list)",
            "command(herdr notification show)",
            *HERDR_APP_ALLOW_RULES,
            "command(factory-ctl --max-lanes)",
            "command(factory-ctl fleet)",
            "command(factory-ctl niche-research)",
            "command(factory-ctl status)",
            "command(factory-ctl progress)",
            "command(factory-ctl policy)",
            "command(factory-ctl preflight)",
            "command(factory-ctl ci-logs)",
            "command(factory-ctl ci-wait)",
            "command(factory-ctl clear-blocker)",
            "command(factory-ctl approve-done)",
            "command(factory-ctl cleanup)",
            "command(factory-ctl cancel)",
            "command(factory-ctl hold)",
            "command(factory-ctl unhold)",
            "command(factory-ctl wiki)",
            "command(factory-ctl wiki-lock)",
            "command(factory-ctl drain)",
            "command(factory-ctl resume)",
            "command(factory-ctl stats)",
            "command(factory-ctl permissions)",
            "command(factory-ctl experiments list)",
            "command(factory-ctl experiments report)",
            "command(factory-ctl agent list)",
            "command(factory-ctl agent get)",
            "command(factory-ctl agent read)",
            "command(factory-ctl agent prompt)",
            "command(factory-ctl notify)",
            "command(factory-ctl alert)",
            "command(factory-ctl decide)",
            "command(factory-ctl repo-init)",
            "command(factory-ctl repo-init-check)",
            "command(bd show)",
            "command(bd list)",
            "command(bd ready)",
            CEO_BD_ALLOW_RULE,
            *GIT_CEO_ALLOW_RULES,
            "mcp(honcho_honcho/honcho_profile)",
            "mcp(honcho_honcho/honcho_context)",
            "mcp(honcho_honcho/honcho_search)",
            "mcp(honcho_honcho/honcho_reasoning)",
        ]
        perms: dict[str, list[str]] = {
            "deny": _expand_rules([*tpl["deny"], *CEO_HARD_DENY], mapping),
            "allow": _expand_rules([*allow_rules, *KUBECTL_READONLY_ALLOW_RULES], mapping),
        }
        ask_rules = _expand_rules(tpl["ask"], mapping)
        if ask_rules:
            perms["ask"] = ask_rules
        settings = {
            "agentMode": "auto",
            "toolPermission": "proceed-in-sandbox",
            "trustedWorkspaces": [str(hq_dir), str(worktrees_dir), str(config_dir), str(wiki_dir)],
            "allowNonWorkspaceAccess": True,
            "permissions": perms,
        }
        out = hq_dir / "ceo-settings.json"
        write_json(out, settings)
        self._ensure_hq_role_persistence(hq_dir)
        return out

    def _write_proactive_settings(self, hq_dir: Path) -> Path:
        home = Path.home()
        worktrees_dir = home / ".herdr/worktrees"
        config_dir = self.prompts_dir.parent
        wiki_dir = load_wiki_config().wiki_dir
        mapping = {
            "home": str(home),
            "hq_dir": str(hq_dir),
            "worktrees_dir": str(worktrees_dir),
            "config_dir": str(config_dir),
            "wiki_dir": str(wiki_dir),
        }
        tpl = self._load_permissions_template()["ceo"]
        proactive_extra_allow = [
            "command(factory-ctl spawn)",
            "command(factory-ctl repo-init)",
            "command(factory-ctl repo-init-check)",
            "command(factory-ctl flash-bump)",
            "command(factory-ctl proactive)",
            "command(factory-ctl advise)",
            "command(factory-ctl beads-watch)",
            "command(factory-ctl bead)",
            "command(factory-ctl ci-logs)",
            "command(factory-ctl ci-wait)",
            "command(factory-ctl release)",
            "command(factory-ctl kube-watch)",
            "command(factory-ctl thinker-watch)",
            "command(factory-ctl niche-research)",
            "command(factory-ctl decide)",
            "command(factory-ctl --help)",
            "command(herdr space list)",
            "command(herdr space get)",
            "command(bd create)",
            "command(bd update)",
            "command(bd close)",
            "command(bd label)",
            "command(bd comments)",
            "command(bd dolt pull)",
            "command(bd dolt push)",
            PROACTIVE_BD_ALLOW_RULE,
            *GIT_CEO_ALLOW_RULES,
            *KUBECTL_READONLY_ALLOW_RULES,
        ]
        perms: dict[str, list[str]] = {
            "deny": _expand_rules([*tpl["deny"], *CEO_HARD_DENY], mapping),
            "allow": _expand_rules([*tpl["allow"], *HERDR_APP_ALLOW_RULES, *proactive_extra_allow], mapping),
        }
        ask_rules = _expand_rules(tpl["ask"], mapping)
        if ask_rules:
            perms["ask"] = ask_rules
        settings = {
            "agentMode": "auto",
            "toolPermission": "proceed-in-sandbox",
            "trustedWorkspaces": [str(hq_dir), str(worktrees_dir), str(config_dir), str(wiki_dir)],
            "allowNonWorkspaceAccess": True,
            "permissions": perms,
        }
        out = hq_dir / "proactive-settings.json"
        write_json(out, settings)
        self._ensure_hq_role_persistence(hq_dir)
        return out

    def _write_lane_settings(
        self,
        wt_path: Path,
        *,
        repo_name: str | None = None,
        repo_root: str | Path | None = None,
    ) -> Path:
        home = Path.home()
        config_dir = self.prompts_dir.parent
        wiki_cfg = load_wiki_config()
        wiki_dir = wiki_cfg.wiki_dir
        fdir = factory_dir(wt_path)
        mapping = {
            "home": str(home),
            "worktree": str(wt_path),
            "factory_dir": str(fdir),
            "config_dir": str(config_dir),
            "wiki_dir": str(wiki_dir),
        }
        loaded = self._load_permissions_template()
        tpl = loaded["lane"]
        repo_cfg = loaded["repos"].get(repo_name or "", {"allow": [], "ask": [], "deny": []})
        default_allow = [
            "read_file({worktree})",
            "read_file({config_dir})",
            "read_file({wiki_dir})",
            "write_file({factory_dir})",
            "write_file({worktree})",
            *(["write_file({wiki_dir}/RW)"] if wiki_cfg.mode == "direct" else []),
            "command(factory-ctl)",
            "command({home}/.local/bin/factory-ctl)",
            "command(factory/.local/bin/factory-ctl)",
            "command(./factory/.local/bin/factory-ctl)",
            "command(python3 factory/.local/bin/factory-ctl)",
            "command(herdr agent list)",
            "command(herdr agent get)",
            "command(herdr agent read)",
            "command(herdr agent prompt)",
            "command(herdr notification show)",
            *HERDR_APP_ALLOW_RULES,
            "command(bd)",
            "command(pi-team-run)",
            *GIT_LANE_ALLOW_RULES,
            *LANE_SCRIPTS_ALLOW_RULES,
            *LANE_CURL_READONLY_ALLOW_RULES,
            *LANE_DOCKER_READONLY_ALLOW_RULES,
            "command(python3 -m compileall)",
            "command(python3 -m pytest)",
            "command(python3 -m py_compile)",
            "mcp(honcho_honcho/*)",
        ]
        base_allow = list(tpl["allow"] or default_allow)
        if wiki_cfg.mode == "direct":
            if "write_file({wiki_dir}/RW)" not in base_allow:
                base_allow.append("write_file({wiki_dir}/RW)")
        else:
            base_allow = [r for r in base_allow if r != "write_file({wiki_dir}/RW)"]
        allow_src = [*base_allow, *repo_cfg["allow"]]
        deny_src = [*tpl["deny"], *repo_cfg["deny"], *LANE_HARD_DENY]
        ask_src = [*tpl["ask"], *repo_cfg["ask"]]
        perms: dict[str, list[str]] = {
            "deny": _expand_rules(deny_src, mapping),
            "allow": _expand_rules(allow_src, mapping),
        }
        ask_rules = _expand_rules(ask_src, mapping)
        if ask_rules:
            perms["ask"] = ask_rules
        trusted: list[str] = []
        trusted_candidates = [str(wt_path), str(wt_path.parent), str(config_dir), str(wiki_dir), *_lane_metadata_dirs(repo_root)]
        for entry in trusted_candidates:
            if entry and entry not in trusted:
                trusted.append(entry)
        settings = {
            "agentMode": "auto",
            "toolPermission": "proceed-in-sandbox",
            "trustedWorkspaces": trusted,
            "allowNonWorkspaceAccess": True,
            "permissions": perms,
        }
        out = fdir / "pane-settings.json"
        write_json(out, settings)
        return out

    def _find_existing_hq(self) -> tuple[str | None, str | None]:
        """Return (existing_hq_workspace_id, existing_ceo_workspace_id) from live Herdr state."""
        hq_ws: str | None = None
        ceo_ws: str | None = None
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return None, None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == "factory-hq" and ws.get("workspace_id"):
                    hq_ws = str(ws["workspace_id"])
                    break
        except Exception:
            pass
        try:
            for ag in self.herdr.agent_list():
                if not isinstance(ag, dict):
                    continue
                if str(ag.get("name") or "").strip().lower() == "ceo":
                    ceo_ws = str(ag.get("workspace_id") or "")
                    break
        except Exception:
            pass
        return hq_ws, ceo_ws

    @staticmethod
    def _fleet_wake_key(machine: str, pkt: Mapping[str, Any]) -> str:
        lane_id = str(pkt.get("lane_id") or "")
        event_name = str(pkt.get("event") or "")
        stage = str(pkt.get("stage") or "")
        remote_wake = str(pkt.get("wake_key") or "")
        wake_key = f"fleet:{machine}:{lane_id}:{event_name}:{stage}"
        if remote_wake:
            wake_key += f":{remote_wake}"
        wake_retry = int(pkt.get("wake_retry") or 0)
        if wake_retry > 0:
            wake_key += f":retry:{wake_retry}"
        return wake_key

    @staticmethod
    def _clean_ceo_packet(pkt: Mapping[str, Any], *, machine: str | None = None) -> dict[str, Any]:
        cleaned = {k: v for k, v in pkt.items() if k not in ("wake_key", "relayed_to_master", "relayed_at")}
        if machine:
            cleaned.setdefault("machine", machine)
        return cleaned

    def _load_relayed_fleet_wake_keys(self, *, lookback_s: float | None = None) -> set[str]:
        epoch_events = self.ledger.list_events(kind="ceo_session_epoch")
        epoch_id = max((int(ev.id or 0) for ev in epoch_events), default=0)
        latest_epoch_ts = max((float(ev.created_at or 0.0) for ev in epoch_events), default=0.0)
        latest_epoch_reason = ""
        if epoch_events:
            latest_ev = max(epoch_events, key=lambda ev: int(ev.id or 0))
            if isinstance(latest_ev.payload, dict):
                latest_epoch_reason = str(latest_ev.payload.get("reason") or "")
        window_s = float(lookback_s) if lookback_s is not None else 0.0
        if window_s <= 0.0 and latest_epoch_reason in ("boot_recovery", "reboot", "hq_rotate"):
            window_s = 300.0
        cutoff_ts = (latest_epoch_ts - window_s) if (window_s > 0.0 and latest_epoch_ts > 0.0) else None
        keys: set[str] = set()
        for ev in self.ledger.list_events(kind="fleet_ceo_wake"):
            if not isinstance(ev.payload, dict) or not ev.payload.get("wake_key"):
                continue
            ev_id = int(ev.id or 0)
            ev_ts = float(ev.created_at or 0.0)
            if ev_id > epoch_id or (cutoff_ts is not None and ev_ts >= cutoff_ts):
                keys.add(str(ev.payload["wake_key"]))
        return keys

    def _load_last_ceo_session_epoch_ts(self) -> float:
        epoch_events = self.ledger.list_events(kind="ceo_session_epoch")
        return max((float(ev.created_at or 0.0) for ev in epoch_events), default=0.0)

    def _load_latest_ceo_prompt_event_id(self) -> int:
        try:
            prompt_evs = self.ledger.list_events(kind="ceo_prompted", limit=1)
            dec_evs = self.ledger.list_events(kind="human_decision_delivered", limit=5)
            ids = [int(ev.id) for ev in prompt_evs]
            for ev in dec_evs:
                p = ev.payload or {}
                if p.get("target_agent") == "ceo" or p.get("via") in ("direct", "direct:ceo_fallback", "launch_ceo", "ceo_inbox"):
                    ids.append(int(ev.id))
            return max(ids, default=0)
        except Exception:
            return 0

    def _prepare_ceo_prompt(self, *, source: str = "controller") -> None:
        self._ignore_next_ceo_reply_clear = True
        self._record_singleton_prompt("ceo")
        try:
            self.ledger.record_event("ceo_prompted", {"role": "ceo", "source": source})
            latest = self.ledger.list_events(kind="ceo_prompted", limit=1)
            if latest:
                self._last_consumed_ceo_prompt_id = max(self._last_consumed_ceo_prompt_id, int(latest[-1].id))
        except Exception:
            pass

    def _consume_cross_process_ceo_prompt(self, *, max_age_s: float = 60.0) -> bool:
        now = time.time()
        matched_id = 0
        try:
            for ev in self.ledger.list_events(kind="ceo_prompted", limit=5):
                if int(ev.id) > self._last_consumed_ceo_prompt_id and (now - float(ev.created_at or 0.0)) <= max_age_s:
                    matched_id = max(matched_id, int(ev.id))
            for ev in self.ledger.list_events(kind="human_decision_delivered", limit=8):
                p = ev.payload or {}
                if p.get("target_agent") != "ceo" and p.get("via") not in ("direct", "direct:ceo_fallback", "launch_ceo", "ceo_inbox"):
                    continue
                if int(ev.id) > self._last_consumed_ceo_prompt_id and (now - float(ev.created_at or 0.0)) <= max_age_s:
                    matched_id = max(matched_id, int(ev.id))
        except Exception:
            return False
        if matched_id > self._last_consumed_ceo_prompt_id:
            self._last_consumed_ceo_prompt_id = matched_id
            return True
        return False

    def _ceo_last_prompt_is_programmatic(self) -> bool:
        if self.dry_run or getattr(self.herdr, "dry_run", False):
            return False
        try:
            raw = self.herdr.agent_read("ceo", lines=80)
        except Exception:
            return False
        if not raw:
            return False
        return _is_programmatic_ceo_prompt(raw)

    def _record_singleton_prompt(self, role: str) -> None:
        norm = str(role or "").strip().lower()
        if norm in ("ceo", "proactive"):
            self._singleton_last_prompt_at[norm] = time.monotonic()

    def _record_ceo_session_epoch(
        self,
        *,
        reason: str,
        session_id: str | None = None,
        prev_session_id: str | None = None,
    ) -> None:
        self._relayed_fleet_wake_keys.clear()
        payload: dict[str, Any] = {"reason": reason}
        if session_id:
            payload["session_id"] = session_id
        if prev_session_id:
            payload["prev_session_id"] = prev_session_id
        self.ledger.record_event("ceo_session_epoch", payload)
        self._last_ceo_session_epoch_ts = time.time()

    def _record_fleet_ceo_wake(
        self,
        wake_key: str,
        *,
        machine: str,
        packet: Mapping[str, Any],
        relayed_to_master: bool = False,
    ) -> None:
        self._relayed_fleet_wake_keys.add(wake_key)
        payload: dict[str, Any] = {
            "machine": machine,
            "wake_key": wake_key,
            "packet": dict(packet),
        }
        if relayed_to_master:
            payload["relayed_to_master"] = True
        self.ledger.record_event("fleet_ceo_wake", payload)

    def _collect_fleet_pending_ceo_packets(
        self,
        *,
        snapshots: Sequence[RemoteHostSnapshot] | None = None,
        include_already_relayed: bool = True,
        force_refresh: bool = False,
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """Collect pending CEO packets across reachable fleet snapshots for Master HQ."""
        if not self.fleet_config.is_master():
            return []
        can_live_refresh = not self.dry_run and not getattr(self.herdr, "dry_run", False)
        snaps = (
            list(snapshots)
            if snapshots is not None
            else ([] if (force_refresh and can_live_refresh) else list(self._fleet_snapshots))
        )
        if not snaps and can_live_refresh:
            try:
                poll_cfg = replace(self.fleet_config, poll_timeout_s=min(float(self.fleet_config.poll_timeout_s), 10.0))
                snaps = collect_fleet_snapshots(
                    poll_cfg,
                    include_beads=False,
                    include_skills=False,
                    include_tokens=False,
                    hc_binary=self.herdr.hc_binary,
                )
            except Exception:
                snaps = []
        if not snaps and self._fleet_snapshots:
            snaps = list(self._fleet_snapshots)
        out: list[tuple[str, str, dict[str, Any]]] = []
        for snap in snaps:
            if not snap.ok:
                continue
            for pkt in snap.pending_ceo_packets:
                wake_key = self._fleet_wake_key(snap.machine, pkt)
                if not include_already_relayed and wake_key in self._relayed_fleet_wake_keys:
                    continue
                cleaned = self._clean_ceo_packet(pkt, machine=snap.machine)
                out.append((wake_key, snap.machine, cleaned))
        return out

    @staticmethod
    def _compact_blocker_inline(blocker: Mapping[str, Any] | None) -> dict[str, Any]:
        if not isinstance(blocker, Mapping):
            return {}
        out: dict[str, Any] = {}
        limits = (
            ("stage", 32),
            ("goal", 240),
            ("decision", 300),
            ("summary", 400),
            ("reason", 400),
            ("failure", 400),
            ("error", 300),
            ("detail", 400),
            ("context", 400),
            ("pr_url", 240),
            ("branch", 120),
            ("sha", 64),
            ("head_sha", 64),
            ("commit_sha", 64),
            ("source_sha", 64),
            ("base_sha", 64),
            ("suggested_action", 300),
            ("recommended", 240),
            ("risk", 240),
        )
        for key, limit in limits:
            val = blocker.get(key)
            if isinstance(val, str):
                cleaned = normalize_decision_text(val)
                if cleaned:
                    out[key] = cleaned[:limit]
        if isinstance(blocker.get("needs_human"), bool):
            out["needs_human"] = blocker["needs_human"]
        ev = _compact_evidence_value(blocker.get("evidence"))
        if ev:
            out["evidence"] = ev
        opts = blocker.get("options")
        if isinstance(opts, list) and opts:
            cleaned_opts = [
                normalize_decision_text(str(x))[:200]
                for x in opts[:9]
                if normalize_decision_text(str(x))
            ]
            if cleaned_opts:
                out["options"] = cleaned_opts
        files = blocker.get("files_changed")
        if isinstance(files, list):
            out["files_changed_count"] = len(files)
            if files:
                out["files_changed"] = [str(x).strip() for x in files[:8] if str(x).strip()]
        tests = blocker.get("tests_run")
        if isinstance(tests, list):
            out["tests_run_count"] = len(tests)
            if tests:
                out["tests_run"] = [
                    " ".join(normalize_decision_text(str(x)).splitlines()).strip()[:160]
                    for x in tests[:6]
                    if normalize_decision_text(str(x))
                ]
        return out

    @staticmethod
    def _ceo_rewake_cooldown_seconds() -> float:
        raw = os.environ.get("FACTORY_CEO_REWAKE_COOLDOWN_S", "").strip()
        if not raw:
            return DEFAULT_CEO_REWAKE_COOLDOWN_S
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_CEO_REWAKE_COOLDOWN_S

    @staticmethod
    def _auto_approve_done_enabled() -> bool:
        raw = os.environ.get("FACTORY_AUTO_APPROVE_DONE", "1").strip().lower()
        return raw not in ("0", "false", "no", "off")

    @staticmethod
    def _needs_ceo_retry_base_seconds() -> float:
        raw = os.environ.get("FACTORY_NEEDS_CEO_RETRY_SECONDS", "").strip()
        if not raw:
            return DEFAULT_NEEDS_CEO_RETRY_BASE_SECONDS
        try:
            return float(raw)
        except ValueError:
            return DEFAULT_NEEDS_CEO_RETRY_BASE_SECONDS

    @staticmethod
    def _needs_ceo_max_retries() -> int:
        raw = os.environ.get("FACTORY_NEEDS_CEO_MAX_RETRIES", "").strip()
        if not raw:
            return DEFAULT_NEEDS_CEO_MAX_RETRIES
        try:
            return max(0, int(raw))
        except ValueError:
            return DEFAULT_NEEDS_CEO_MAX_RETRIES

    @staticmethod
    def _needs_ceo_retry_max_backoff_seconds() -> float:
        raw = os.environ.get("FACTORY_NEEDS_CEO_RETRY_MAX_BACKOFF_SECONDS", "").strip()
        if not raw:
            return DEFAULT_NEEDS_CEO_RETRY_MAX_BACKOFF_SECONDS
        try:
            return max(1.0, float(raw))
        except ValueError:
            return DEFAULT_NEEDS_CEO_RETRY_MAX_BACKOFF_SECONDS

    @staticmethod
    def _ceo_wake_pending_retry_seconds() -> float:
        raw = os.environ.get("FACTORY_CEO_WAKE_PENDING_RETRY_SECONDS", "").strip()
        if not raw:
            return DEFAULT_CEO_WAKE_PENDING_RETRY_SECONDS
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_CEO_WAKE_PENDING_RETRY_SECONDS

    @staticmethod
    def _local_only_close_bead_grace_seconds() -> float:
        raw = os.environ.get("FACTORY_LOCAL_ONLY_CLOSE_BEAD_GRACE_SECONDS", "").strip()
        if not raw:
            return DEFAULT_LOCAL_ONLY_CLOSE_BEAD_GRACE_SECONDS
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_LOCAL_ONLY_CLOSE_BEAD_GRACE_SECONDS

    def _assess_local_only_worktree_safety(self, lane: LaneRecord, *, wt: Path) -> dict[str, Any]:
        if not wt.is_dir() or not (wt / ".git").exists():
            return {
                "safe": False,
                "reason": "not_a_git_worktree",
                "head_sha": "",
                "dirty_files": [],
                "has_unique_commits": False,
                "contained_in_ref": "",
            }
        status_proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            check=False,
        )
        if status_proc.returncode != 0:
            return {
                "safe": False,
                "reason": "git_status_failed",
                "head_sha": "",
                "dirty_files": [],
                "has_unique_commits": False,
                "contained_in_ref": "",
            }
        dirty_files: list[str] = []
        base_ref = f"origin/{lane.base_branch}" if lane.base_branch else ""
        for ln in status_proc.stdout.splitlines():
            if not ln.strip():
                continue
            is_untracked = ln.startswith("?? ")
            path = ln[3:].strip()
            if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            if path == FACTORY_DIR_NAME or (path.startswith(f"{FACTORY_DIR_NAME}/") and " -> " not in path):
                continue
            if is_untracked and base_ref:
                candidate_file = wt / path
                if candidate_file.is_file() and not candidate_file.is_symlink():
                    committed = subprocess.run(
                        ["git", "show", f"{base_ref}:{path}"],
                        cwd=str(wt),
                        capture_output=True,
                        check=False,
                    )
                    if committed.returncode == 0:
                        try:
                            if candidate_file.read_bytes() == committed.stdout:
                                continue
                        except OSError:
                            pass
            dirty_files.append(path)
        if dirty_files:
            return {
                "safe": False,
                "reason": "dirty_worktree",
                "head_sha": "",
                "dirty_files": dirty_files,
                "has_unique_commits": False,
                "contained_in_ref": "",
            }
        head_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            check=False,
        )
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        if not head_sha:
            return {
                "safe": False,
                "reason": "missing_head_sha",
                "head_sha": "",
                "dirty_files": [],
                "has_unique_commits": False,
                "contained_in_ref": "",
            }
        raw_candidates = [
            lane.base_sha.strip() if lane.base_sha else "",
            f"origin/{lane.base_branch}" if lane.base_branch else "",
            f"refs/heads/{lane.base_branch}" if lane.base_branch else "",
        ]
        candidate_refs: list[str] = []
        for ref in raw_candidates:
            if ref and ref not in candidate_refs:
                candidate_refs.append(ref)
        resolved_any = False
        for ref in candidate_refs:
            verify_proc = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                cwd=str(wt),
                capture_output=True,
                text=True,
                check=False,
            )
            if verify_proc.returncode != 0:
                continue
            resolved_any = True
            anc_proc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", head_sha, ref],
                cwd=str(wt),
                capture_output=True,
                text=True,
                check=False,
            )
            if anc_proc.returncode == 0:
                return {
                    "safe": True,
                    "reason": "clean_no_diff",
                    "head_sha": head_sha,
                    "dirty_files": [],
                    "has_unique_commits": False,
                    "contained_in_ref": ref,
                }
        if not resolved_any:
            return {
                "safe": False,
                "reason": "missing_base_ref",
                "head_sha": head_sha,
                "dirty_files": [],
                "has_unique_commits": True,
                "contained_in_ref": "",
            }
        return {
            "safe": False,
            "reason": "unmerged_commits",
            "head_sha": head_sha,
            "dirty_files": [],
            "has_unique_commits": True,
            "contained_in_ref": "",
        }

    def _build_pending_ceo_packet_for_lane(self, lane: LaneRecord) -> dict[str, Any] | None:
        if lane.status in ("CLEANED", "CANCELLED", "HELD"):
            return None
        wt = Path(lane.worktree_path)
        fdir = wt / FACTORY_DIR_NAME
        pkt: dict[str, Any] | None = None
        if lane.stage == "done" and lane.status == "DONE" and wt.exists():
            hq_approved = (fdir / "hq_approved.json").is_file() or bool(
                self.ledger.list_events(lane_id=lane.lane_id, kind="hq_approved")
            )
            if not hq_approved:
                if lane.delivery_mode == "local-only":
                    bead_closed = self._is_bead_closed(lane, fdir)
                    closeout = read_json(fdir / "closeout.json") or {}
                    closeout_complete = isinstance(closeout, Mapping) and closeout.get("status") in ("done", "skipped")
                    honcho_check = assess_honcho_closeout(
                        closeout if isinstance(closeout, dict) else {},
                        delivery_mode=lane.delivery_mode,
                    )
                    honcho_failed = honcho_check["status"] == "failed" or (
                        self._require_honcho_enabled() and honcho_check["status"] == "missing"
                    )
                    safety = self._assess_local_only_worktree_safety(lane, wt=wt)
                    if safety["safe"] and (bead_closed or closeout_complete) and not honcho_failed:
                        return None
                    pkt = {
                        "event": "DONE",
                        "lane_id": lane.lane_id,
                        "issue_id": lane.issue_id,
                        "delivery_mode": lane.delivery_mode,
                        "candidate_sha256": lane.last_candidate_sha,
                        "repair_rounds": lane.repair_rounds,
                        "worktree_clean": bool(safety["safe"]),
                        "bead_closed": bead_closed,
                    }
                    if (fdir / "closeout.json").is_file():
                        pkt["closeout_path"] = str(fdir / "closeout.json")
                    if honcho_failed:
                        pkt["honcho_error"] = honcho_check["reason"]
                    if not safety["safe"]:
                        pkt["local_changes_reason"] = safety["reason"]
                        if safety["dirty_files"]:
                            pkt["dirty_files"] = safety["dirty_files"][:10]
                else:
                    delivery = read_json(fdir / "delivery.json")
                    release_gate = self._assess_lane_release_gate(
                        lane,
                        fdir=fdir,
                        delivery=delivery if isinstance(delivery, dict) else None,
                        ensure_tracked=False,
                    )
                    if release_gate["state"] in ("waiting", "await_approval") or release_gate.get("reason") == "missing_release_record":
                        return None
                    pkt = {
                        "event": "DONE",
                        "lane_id": lane.lane_id,
                        "issue_id": lane.issue_id,
                        "delivery_mode": lane.delivery_mode,
                        "delivery_path": str(fdir / "delivery.json"),
                        "closeout_path": str(fdir / "closeout.json"),
                        "repair_rounds": lane.repair_rounds,
                    }
                    if release_gate["state"] == "failed":
                        pkt["release_gate"] = {
                            k: v for k, v in release_gate.items() if k != "release"
                        }
            elif is_cleanup_hold(lane):
                wake_key = lane.last_ceo_wake_key or ""
                suppress_hold = False
                if wake_key.startswith("cleanup_hold:"):
                    all_alerts = self.ledger.list_alerts(open_only=False, lane_id=lane.lane_id)
                    latest_wake_ts = 0.0
                    for ev in reversed(self.ledger.list_events(lane_id=lane.lane_id, kind="ceo_wake")):
                        if isinstance(ev.payload, dict) and ev.payload.get("wake_key") == wake_key:
                            latest_wake_ts = float(ev.created_at or 0.0)
                            break
                    has_open_non_intake = any(
                        a.status == "open" and a.source != "await_intake"
                        for a in all_alerts
                    )
                    has_resolved_hold_alert = any(
                        a.status != "open"
                        and (
                            (
                                a.source == "cleanup_hold"
                                and (latest_wake_ts == 0.0 or (a.resolved_at or 0.0) >= latest_wake_ts)
                            )
                            or (
                                a.source != "await_intake"
                                and latest_wake_ts > 0.0
                                and (a.resolved_at or 0.0) >= latest_wake_ts
                            )
                        )
                        for a in all_alerts
                    )
                    suppress_hold = not has_open_non_intake and has_resolved_hold_alert
                if not suppress_hold:
                    pkt = {
                        "event": "BLOCKED",
                        "lane_id": lane.lane_id,
                        "stage": "cleanup",
                        "failure": lane.blocker_summary or "cleanup_hold",
                        "cleanup_audit_path": str(fdir / "cleanup_audit.json"),
                        "needs_human": False,
                    }
        elif lane.status == "NEEDS_CEO":
            wake_key = lane.last_ceo_wake_key or ""
            if wake_key.startswith("stale:"):
                active_pane = (
                    _agent_name("build", lane.lane_id)
                    if lane.stage in ("implement", "deliver")
                    else _agent_name("brain", lane.lane_id)
                )
                pkt = {
                    "event": "STALE",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "active_pane": active_pane,
                    "failure": lane.blocker_summary or "stale_idle",
                    "worktree_path": lane.worktree_path,
                    "needs_human": False,
                }
            else:
                pkt = {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "blocker_path": str(fdir / "blocker.json"),
                    "failure": lane.blocker_summary or "blocked",
                    "needs_human": False,
                }
                blocker_inline = self._compact_blocker_inline(read_json(fdir / "blocker.json"))
                if blocker_inline:
                    pkt["blocker"] = blocker_inline
                ci_fail_path = fdir / "ci_failure.json"
                if wake_key.startswith("deliver_ci:") or ci_fail_path.is_file():
                    if (fdir / "delivery.json").is_file():
                        pkt["delivery_path"] = str(fdir / "delivery.json")
                    if ci_fail_path.is_file():
                        pkt["ci_failure_path"] = str(ci_fail_path)
                        ci_doc = read_json(ci_fail_path) or {}
                        if ci_doc.get("combined_summary"):
                            pkt["ci_failure_summary"] = str(ci_doc["combined_summary"])[:1200]
        elif lane.status == "WAIT_WIKI_LOCK":
            info = self._inspect_wiki_lock()
            if info and info["state"] in ("orphaned", "stale", "stale_external"):
                holder = str(info["holder"])
                pkt = {
                    "event": "CONFLICT",
                    "reason": f"wiki_lock_{info['state']}",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "holder": holder,
                    "lock_state": info["state"],
                    "lock_age_seconds": int(info["age_seconds"]),
                    "failure": info["reason"],
                    "recommended": f"Run factory-ctl wiki-lock status; if {holder} is no longer active, run factory-ctl wiki-lock release --lane {holder}",
                    "needs_human": False,
                }
        return pkt

    def _reconstruct_lane_ceo_packet(self, lane: LaneRecord) -> dict[str, Any] | None:
        wake_key = lane.last_ceo_wake_key or ""
        for ev in reversed(self.ledger.list_events(lane_id=lane.lane_id, kind="ceo_wake")):
            if not isinstance(ev.payload, dict):
                continue
            if wake_key and ev.payload.get("wake_key") != wake_key:
                continue
            raw_pkt = ev.payload.get("packet")
            if isinstance(raw_pkt, dict):
                return dict(raw_pkt)
        return self._build_pending_ceo_packet_for_lane(lane)

    def _collect_pending_ceo_packets(self) -> list[dict[str, Any]]:
        packets: list[dict[str, Any]] = []
        for lane in self.ledger.list_lanes(active_only=False):
            pkt = self._build_pending_ceo_packet_for_lane(lane)
            if pkt is not None:
                if lane.last_ceo_wake_key:
                    pkt["wake_key"] = lane.last_ceo_wake_key
                    if self.fleet_config.is_worker() and not lane.ceo_wake_pending:
                        for ev in reversed(self.ledger.list_events(lane_id=lane.lane_id, kind="ceo_wake")):
                            if isinstance(ev.payload, dict) and ev.payload.get("wake_key") == lane.last_ceo_wake_key:
                                if ev.payload.get("relayed_to_master"):
                                    pkt["relayed_to_master"] = True
                                    if ev.created_at:
                                        pkt["relayed_at"] = float(ev.created_at)
                                break
                if lane.ceo_wake_retries > 0:
                    pkt["wake_retry"] = int(lane.ceo_wake_retries)
                packets.append(pkt)
        return packets

    def _agy_home(self) -> Path | None:
        if self.agy_brain_dir is not None:
            return self.agy_brain_dir.parent
        return None

    def _agy_pane_log_path(self, label: str) -> Path:
        return _agy_pane_log_path(label, agy_home=self._agy_home())

    def _hq_sessions_path(self) -> Path:
        return self.ledger.db_path.parent / "hq-sessions.json"

    def _read_hq_sessions(self) -> dict[str, str]:
        raw = read_json(self._hq_sessions_path())
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for role, sid in raw.items():
            if isinstance(role, str) and isinstance(sid, str) and is_valid_agy_session_id(sid):
                out[role] = sid.strip()
        return out

    def _write_hq_sessions(self, sessions: dict[str, str]) -> None:
        write_json(self._hq_sessions_path(), dict(sessions))

    @staticmethod
    def _extract_agent_session_id(agent: dict[str, Any]) -> str | None:
        sess = agent.get("agent_session")
        if isinstance(sess, dict):
            cand = sess.get("value") or sess.get("id")
            if is_valid_agy_session_id(cand):
                return str(cand).strip()
        labels = agent.get("labels")
        if isinstance(labels, dict):
            cand = labels.get("factory.session")
            if is_valid_agy_session_id(cand):
                return str(cand).strip()
        return None

    def _record_agent_sessions(self, agents: list[dict[str, Any]]) -> None:
        hq_sessions: dict[str, str] | None = None
        hq_dirty = False
        pane_role_map: dict[str, tuple[LaneRecord, str]] = {}
        name_role_map: dict[str, tuple[LaneRecord, str] | None] = {}
        for ln in self.ledger.list_lanes(active_only=True):
            for role_key, pid in (("orch", ln.orch_pane), ("brain", ln.brain_pane), ("build", ln.build_pane)):
                if pid:
                    pane_role_map[pid] = (ln, role_key)
                agent_nm = _agent_name(role_key, ln.lane_id)
                if agent_nm in name_role_map:
                    name_role_map[agent_nm] = None
                else:
                    name_role_map[agent_nm] = (ln, role_key)

        now_ts = time.time()
        for agent in agents:
            if not isinstance(agent, dict):
                continue
            pane_id = str(agent.get("pane_id") or "")
            name = str(agent.get("name") or "")
            is_singleton = name in ("ceo", "proactive")
            lane_role = pane_role_map.get(pane_id) if pane_id else None
            if lane_role is None and name in name_role_map:
                lane_role = name_role_map[name]
            elif lane_role is None and "-" in name:
                role_prefix, lane_suffix = name.split("-", 1)
                if role_prefix in ("orch", "brain", "build") and lane_suffix:
                    lane_obj = self.ledger.get_lane(lane_suffix)
                    if lane_obj is not None:
                        lane_role = (lane_obj, role_prefix)
            if not is_singleton and lane_role is None:
                continue

            sid = self._extract_agent_session_id(agent)
            if not sid and pane_id and not self.dry_run:
                has_recorded = False
                if is_singleton:
                    if hq_sessions is None:
                        hq_sessions = self._read_hq_sessions()
                    has_recorded = bool(hq_sessions.get(name))
                elif lane_role is not None:
                    lane_obj, role_key = lane_role
                    sessions_meta = (lane_obj.pipeline_meta or {}).get("sessions")
                    has_recorded = isinstance(sessions_meta, dict) and bool(sessions_meta.get(role_key))
                last_probe = self._session_probe_ts.get(pane_id, 0.0)
                if not has_recorded or (now_ts - last_probe) >= 60.0:
                    self._session_probe_ts[pane_id] = now_ts
                    try:
                        probed = self.herdr.agent_get(pane_id)
                        if isinstance(probed, dict):
                            sid = self._extract_agent_session_id(probed)
                    except Exception:
                        pass

            if not sid:
                continue
            if pane_id and self._session_label_cache.get(pane_id) != sid:
                try:
                    self.herdr.pane_set_label(pane_id, "factory.session", sid)
                except Exception:
                    pass
                self._session_label_cache[pane_id] = sid
            if is_singleton:
                if hq_sessions is None:
                    hq_sessions = self._read_hq_sessions()
                prev_sid = hq_sessions.get(name)
                if prev_sid != sid:
                    if name == "ceo" and prev_sid and not self.fleet_config.is_worker():
                        self._pending_ceo_session_replay = (sid, prev_sid)
                    hq_sessions[name] = sid
                    hq_dirty = True
            elif lane_role is not None:
                lane_obj, role_key = lane_role
                fresh_lane = self.ledger.get_lane(lane_obj.lane_id) or lane_obj
                meta = dict(fresh_lane.pipeline_meta or {})
                sessions = dict(meta.get("sessions") or {})
                if sessions.get(role_key) != sid:
                    sessions[role_key] = sid
                    meta["sessions"] = sessions
                    self.ledger.update_lane(fresh_lane.lane_id, pipeline_meta=meta)
        if hq_dirty and hq_sessions is not None:
            self._write_hq_sessions(hq_sessions)

    def _pane_session_label(self, pane_id: str | None) -> str | None:
        if not pane_id or self.dry_run:
            return None
        try:
            info = self.herdr.agent_get(pane_id)
        except Exception:
            return None
        if not isinstance(info, dict):
            return None
        labels = info.get("labels")
        if isinstance(labels, dict):
            cand = labels.get("factory.session")
            if is_valid_agy_session_id(cand):
                return str(cand).strip()
        return None

    def _resolve_singleton_resume_session(self, role: str, pane_id: str | None = None) -> str | None:
        agy_home = self._agy_home()
        candidates = [
            self._read_hq_sessions().get(role),
            self._pane_session_label(pane_id),
        ]
        for cand in candidates:
            if is_valid_agy_session_id(cand) and agy_conversation_exists(str(cand), agy_home=agy_home):
                return str(cand).strip()
        return None

    def _resolve_lane_resume_session(self, lane: LaneRecord, role: str, pane_id: str | None = None) -> str | None:
        agy_home = self._agy_home()
        saved = (lane.pipeline_meta or {}).get("sessions")
        saved_sid = saved.get(role) if isinstance(saved, dict) else None
        candidates: list[str | None] = [
            saved_sid,
            self._pane_session_label(pane_id),
        ]
        try:
            discovered = discover_agy_sessions_for_lane(lane, agy_brain_dir=self.agy_brain_dir).get(role, [])
            if discovered:
                candidates.append(discovered[-1][0])
        except Exception:
            pass
        for cand in candidates:
            if is_valid_agy_session_id(cand) and agy_conversation_exists(str(cand), agy_home=agy_home):
                return str(cand).strip()
        return None

    def _launch_ceo_in_pane(
        self,
        ceo_pane: str,
        ceo_settings: Path,
        *,
        resume_session_id: str | None = None,
    ) -> tuple[bool, list[str]]:
        ceo_prompt = self.prompts_dir / "ceo.md"
        worktrees_dir = Path.home() / ".herdr/worktrees"
        try:
            worktrees_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        add_dir_args = ["--add-dir", str(self.prompts_dir.parent)]
        if worktrees_dir.exists():
            add_dir_args.extend(["--add-dir", str(worktrees_dir)])
        ceo_args = _build_agy_pane_args(
            model=MODEL_CEO,
            effort="high",
            settings_path=ceo_settings,
            add_dir_args=add_dir_args,
            log_file=self._agy_pane_log_path("ceo"),
        )
        ceo_args = build_agy_resume_args(ceo_args, resume_session_id, agy_home=self._agy_home())
        resumed = "--resume" in ceo_args
        ceo_blocked = False
        try:
            self.herdr.agent_start("ceo", kind="agy", pane_id=ceo_pane, args=ceo_args)
        except HerdrError as exc:
            err_text = f"{exc} {exc.stderr}".lower()
            if "agent_not_ready" in err_text or "blocked during startup" in err_text:
                ceo_blocked = True
                ceo_st = self._pane_agy_bootstrap_status(ceo_pane, expected_model=MODEL_CEO)
                self._record_agy_startup_error(
                    None,
                    role="ceo",
                    pane_id=ceo_pane,
                    error_kind=self._classify_bootstrap_error_kind(ceo_st, default="startup_blocked"),
                    status_dict=ceo_st,
                    expected_model=MODEL_CEO,
                    recovered=False,
                    excerpt=str(ceo_st.get("excerpt") or f"{exc} {exc.stderr}").strip()[:500],
                    meta={"source": "launch_ceo"},
                )
            else:
                raise
        replayed_lanes: list[str] = []
        if not ceo_blocked:
            if not resumed:
                sessions = self._read_hq_sessions()
                if "ceo" in sessions:
                    del sessions["ceo"]
                    self._write_hq_sessions(sessions)
                self._pending_ceo_session_replay = None
                self._record_ceo_session_epoch(reason="launch_cold")
            pending_decisions = self._collect_undelivered_human_decisions()
            pending_packets = self._collect_pending_ceo_packets()
            fleet_pairs = self._collect_fleet_pending_ceo_packets(
                include_already_relayed=not resumed,
                force_refresh=not resumed,
            )
            clean_packets = [dict(d["packet"]) for d in pending_decisions]
            clean_packets.extend(self._clean_ceo_packet(p) for p in pending_packets)
            replayed_lanes = [str(p["lane_id"]) for p in pending_packets]
            for wake_key, machine, fpkt in fleet_pairs:
                clean_packets.append(fpkt)
                raw_lid = str(fpkt.get("lane_id") or "")
                replayed_lanes.append(qualify_machine_key(machine, raw_lid) if raw_lid else machine)
                self._record_fleet_ceo_wake(wake_key, machine=machine, packet=fpkt)
            if clean_packets:
                self._ceo_inbox.clear()
                events_blob = "\n".join(
                    f"FACTORY_EVENT {json.dumps(p, ensure_ascii=False, sort_keys=True)}"
                    for p in clean_packets
                )
                startup_prompt = (
                    f"Load role instructions from {ceo_prompt}. "
                    f"Process these pending factory events immediately:\n{events_blob}"
                )
                try:
                    self._prepare_ceo_prompt(source="launch_ceo_pending")
                    self.herdr.agent_prompt("ceo", startup_prompt, wait=False)
                    for dec in pending_decisions:
                        self.ledger.record_event(
                            "human_decision_delivered",
                            {"decision_id": dec["decision_id"], "via": "launch_ceo"},
                            lane_id=dec.get("lane_id") or None,
                        )
                except HerdrError as exc:
                    if "blocked" in f"{exc} {exc.stderr}".lower():
                        ceo_blocked = True
                        self._handle_ceo_blocked_transition(ceo_pane, True)
                    else:
                        raise
            elif not resumed:
                startup_prompt = (
                    f"Load role instructions from {ceo_prompt}. "
                    "Stay idle until factory-ctl sends a BLOCKED, STALE, CONFLICT, or DONE packet."
                )
                try:
                    self._prepare_ceo_prompt(source="launch_ceo_idle")
                    self.herdr.agent_prompt("ceo", startup_prompt, wait=False)
                except HerdrError as exc:
                    if "blocked" in f"{exc} {exc.stderr}".lower():
                        ceo_blocked = True
                        self._handle_ceo_blocked_transition(ceo_pane, True)
                    else:
                        raise
        return ceo_blocked, replayed_lanes

    def _flush_pending_ceo_session_replay(self, ceo_status: str | None) -> list[str]:
        if (
            self._pending_ceo_session_replay is None
            or ceo_status in ("working", "blocked")
            or (self._in_process_all and self._ceo_dispatched_this_tick)
        ):
            return []
        if self.fleet_config.is_worker():
            self._pending_ceo_session_replay = None
            return []
        new_sid, prev_sid = self._pending_ceo_session_replay
        self._pending_ceo_session_replay = None
        self._record_ceo_session_epoch(
            reason="session_changed",
            session_id=new_sid,
            prev_session_id=prev_sid,
        )
        pending_packets = self._collect_pending_ceo_packets()
        fleet_pairs = self._collect_fleet_pending_ceo_packets(
            snapshots=self._fleet_snapshots or None,
            include_already_relayed=True,
        )
        clean_packets: list[dict[str, Any]] = []
        replayed_local_lanes: list[tuple[dict[str, Any], str, str]] = []
        replayed_lanes: list[str] = []
        for pkt in pending_packets:
            cleaned = self._clean_ceo_packet(pkt)
            clean_packets.append(cleaned)
            lid = str(pkt.get("lane_id") or "")
            if lid:
                replayed_lanes.append(lid)
                replayed_local_lanes.append((cleaned, lid, str(pkt.get("wake_key") or "")))
        for wake_key, machine, fpkt in fleet_pairs:
            clean_packets.append(fpkt)
            raw_lid = str(fpkt.get("lane_id") or "")
            replayed_lanes.append(qualify_machine_key(machine, raw_lid) if raw_lid else machine)

        def _requeue_replay(err_text: str = "") -> None:
            for pkt, lid, wkey in replayed_local_lanes:
                self._enqueue_ceo_packet(pkt, lane_id=lid, wake_key=wkey)
                ln = self.ledger.get_lane(lid)
                if ln is not None and not ln.ceo_wake_pending:
                    self.ledger.update_lane(lid, ceo_wake_pending=1)
            for wake_key, machine, fpkt in fleet_pairs:
                self._enqueue_ceo_packet(
                    fpkt,
                    lane_id=str(fpkt.get("lane_id") or ""),
                    machine=machine,
                    wake_key=wake_key,
                    is_fleet=True,
                )
            if err_text and "blocked" in err_text.lower():
                self._handle_ceo_blocked_transition(None, True)

        if clean_packets:
            events_blob = "\n".join(
                f"FACTORY_EVENT {json.dumps(p, ensure_ascii=False, sort_keys=True)}"
                for p in clean_packets
            )
            prompt = f"Process these pending factory events immediately:\n{events_blob}"
            try:
                self._prepare_ceo_prompt(source="replay_ceo_session")
                res = self.herdr.agent_prompt("ceo", prompt, wait=False)
                if _prompt_result_not_started(res):
                    _requeue_replay()
                    return []
            except Exception as exc:
                _requeue_replay(f"{exc} {getattr(exc, 'stderr', '')}")
                return []
            now = time.time()
            for wake_key, machine, fpkt in fleet_pairs:
                self._record_fleet_ceo_wake(wake_key, machine=machine, packet=fpkt)
            for pkt, lid, _wkey in replayed_local_lanes:
                ln = self.ledger.get_lane(lid)
                retry_num = int(pkt.get("wake_retry") or 0)
                if ln is not None and (ln.ceo_wake_pending or retry_num > ln.ceo_wake_retries):
                    upd: dict[str, Any] = {"ceo_wake_pending": 0, "last_ceo_wake_at": now}
                    if retry_num > ln.ceo_wake_retries:
                        upd["ceo_wake_retries"] = retry_num
                        upd["ceo_wakes"] = ln.ceo_wakes + 1
                    self.ledger.update_lane(lid, **upd)
            if self._in_process_all and not self.dry_run:
                self._ceo_dispatched_this_tick = True
        return replayed_lanes

    def _hq_command(self, subcmd: str) -> str:
        default_db = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory/state.db"
        if self.ledger.db_path != default_db:
            cmd = f"factory-ctl --db {shlex.quote(str(self.ledger.db_path))} {subcmd}"
        else:
            cmd = f"factory-ctl {subcmd}"
        return with_user_local_path(cmd)

    def _known_hq_panes(self, workspace_id: str) -> tuple[set[str], set[str], set[str]]:
        board_panes: set[str] = set()
        beads_panes: set[str] = set()
        stats_panes: set[str] = set()
        for ev in self.ledger.list_events(kind="factory_up"):
            if str(ev.payload.get("workspace_id") or "") != workspace_id:
                continue
            bp = ev.payload.get("board_pane")
            if bp:
                board_panes.add(str(bp))
            bep = ev.payload.get("beads_pane")
            if bep:
                beads_panes.add(str(bep))
            sp = ev.payload.get("stats_pane")
            if sp:
                stats_panes.add(str(sp))
        return board_panes, beads_panes, stats_panes

    @staticmethod
    def _pane_title(pane: dict[str, Any]) -> str:
        return str(pane.get("terminal_title_stripped") or pane.get("terminal_title") or "").lower()

    @classmethod
    def _pane_is_beads_tracker(cls, pane: dict[str, Any], known_beads_panes: set[str]) -> bool:
        pane_id = str(pane.get("pane_id") or "")
        if pane_id and pane_id in known_beads_panes:
            return True
        return "beads-watch" in cls._pane_title(pane)

    @classmethod
    def _pane_is_stats_watch(cls, pane: dict[str, Any], known_stats_panes: set[str]) -> bool:
        pane_id = str(pane.get("pane_id") or "")
        if pane_id and pane_id in known_stats_panes:
            return True
        title = cls._pane_title(pane)
        return "factory-ctl" in title and "stats" in title

    @classmethod
    def _pane_is_watch_board(cls, pane: dict[str, Any], known_board_panes: set[str]) -> bool:
        pane_id = str(pane.get("pane_id") or "")
        if pane_id and pane_id in known_board_panes:
            return True
        title = cls._pane_title(pane)
        return "factory-ctl" in title and "watch" in title and "beads-watch" not in title and "stats" not in title

    def _is_pane_explicitly_shell(self, pane_id: str) -> bool:
        fn = getattr(self.herdr, "pane_is_shell", None)
        if not callable(fn):
            return False
        try:
            return fn(pane_id) is True
        except Exception:
            return False

    def _ensure_beads_pane(
        self,
        workspace_id: str,
        panes: list[dict[str, Any]],
        cwd: str,
        ceo_pane: str | None = None,
    ) -> tuple[str | None, str | None]:
        known_board, known_beads, known_stats = self._known_hq_panes(workspace_id)
        for p in panes:
            if not isinstance(p, dict) or not self._pane_is_beads_tracker(p, known_beads):
                continue
            pid = str(p.get("pane_id") or "")
            if pid and not p.get("agent") and not p.get("agent_status") and self._is_pane_explicitly_shell(pid):
                self.herdr.pane_run(pid, self._hq_command("beads-watch"))
            return (None, None)
        if len(panes) < 2 or len(panes) >= 4:
            return (None, None)
        if len(panes) >= 3 and not any(self._pane_is_stats_watch(p, known_stats) for p in panes if isinstance(p, dict)):
            return (None, None)
        board_pane: str | None = None
        for p in panes:
            if isinstance(p, dict) and p.get("pane_id") and self._pane_is_watch_board(p, known_board):
                board_pane = str(p["pane_id"])
                break
        if not board_pane:
            for p in panes:
                if isinstance(p, dict) and p.get("pane_id"):
                    pid = str(p["pane_id"])
                    if pid != ceo_pane and not self._pane_is_stats_watch(p, known_stats):
                        board_pane = pid
                        break
        if not board_pane:
            return (None, None)
        beads_split = self.herdr.pane_split(board_pane, direction="down", cwd=cwd, focus=False)
        beads_pane = _extract_pane_id(beads_split)
        if beads_pane:
            self.herdr.pane_run(beads_pane, self._hq_command("beads-watch"))
        return (board_pane, beads_pane)

    def _ensure_stats_pane(
        self,
        workspace_id: str,
        panes: list[dict[str, Any]],
        cwd: str,
        ceo_pane: str | None = None,
    ) -> str | None:
        _, _, known_stats = self._known_hq_panes(workspace_id)
        for p in panes:
            if not isinstance(p, dict) or not self._pane_is_stats_watch(p, known_stats):
                continue
            pid = str(p.get("pane_id") or "")
            if pid and not p.get("agent") and not p.get("agent_status") and self._is_pane_explicitly_shell(pid):
                self.herdr.pane_run(pid, self._hq_command("stats --watch"))
            return None
        if not ceo_pane or len(panes) < 2 or len(panes) >= 4:
            return None
        stats_split = self.herdr.pane_split(ceo_pane, direction="down", cwd=cwd, focus=False)
        stats_pane = _extract_pane_id(stats_split)
        if stats_pane:
            self.herdr.pane_run(stats_pane, self._hq_command("stats --watch"))
        return stats_pane

    def _find_existing_worker(self) -> str | None:
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == "factory-worker" and ws.get("workspace_id"):
                    return str(ws["workspace_id"])
        except Exception:
            pass
        return None

    def _revive_watch_in_workspace(
        self,
        workspace_id: str,
        *,
        exclude_panes: set[str] | None = None,
        require_shell: bool = False,
    ) -> bool:
        try:
            panes = self.herdr.pane_list(workspace_id)
        except Exception:
            panes = []
        known_board, known_beads, known_stats = self._known_hq_panes(workspace_id)
        excluded = exclude_panes or set()
        pane_is_shell_fn = getattr(self.herdr, "pane_is_shell", None) if require_shell else None
        if require_shell and not callable(pane_is_shell_fn):
            return False
        if require_shell:
            for p in panes:
                if not isinstance(p, dict) or not p.get("pane_id"):
                    continue
                pid = str(p["pane_id"])
                if pid in excluded or p.get("agent") or p.get("agent_status"):
                    continue
                if self._pane_is_watch_board(p, known_board) and not pane_is_shell_fn(pid):
                    return False
        target_pane: str | None = None
        for p in panes:
            if not isinstance(p, dict) or not p.get("pane_id"):
                continue
            pid = str(p["pane_id"])
            if pid in excluded:
                continue
            if p.get("agent") or p.get("agent_status"):
                continue
            if self._pane_is_beads_tracker(p, known_beads) or self._pane_is_stats_watch(p, known_stats):
                continue
            if require_shell and not pane_is_shell_fn(pid):
                continue
            if self._pane_is_watch_board(p, known_board):
                target_pane = pid
                break
            if target_pane is None:
                target_pane = pid
        if not target_pane:
            return False
        self.herdr.pane_run(target_pane, self._hq_command("watch"))
        return True

    def ensure_watch_running_best_effort(self) -> bool:
        if self.dry_run or getattr(self.herdr, "dry_run", False):
            return False
        if type(self.herdr) is not HerdrClient or not self.herdr.is_inside_herdr():
            return False
        if is_watch_running(self.ledger.db_path):
            return True
        try:
            if self.fleet_config.is_worker():
                self._up_worker(Path(self.ledger.db_path).parent, focus=False)
                return True
            existing_hq, _ = self._find_existing_hq()
            if existing_hq:
                return self._revive_watch_in_workspace(existing_hq)
            existing_worker = self._find_existing_worker()
            if existing_worker:
                return self._revive_watch_in_workspace(existing_worker)
        except Exception:
            return False
        return False

    def _up_worker(self, hq_dir: Path, *, focus: bool = True, ensure_pane: bool = False) -> dict[str, Any]:
        cwd = str(hq_dir)
        existing_worker = self._find_existing_worker()
        if existing_worker:
            moved = self.herdr.workspace_move(existing_worker, insert_index=0)
            if focus:
                self.herdr.workspace_focus(existing_worker)
            restarted_watch = False
            if not self.dry_run and not getattr(self.herdr, "dry_run", False):
                if ensure_pane:
                    restarted_watch = self._revive_watch_in_workspace(existing_worker, require_shell=True)
                elif not is_watch_running(self.ledger.db_path):
                    restarted_watch = self._revive_watch_in_workspace(existing_worker)
            return {
                "action": "worker_restarted" if restarted_watch else "worker_already_running",
                "role": "worker",
                "master": self.fleet_config.master,
                "workspace_id": existing_worker,
                "pinned_top": moved,
                "restarted_watch": restarted_watch,
            }
        ws = self.herdr.workspace_create("factory-worker", cwd=cwd, focus=focus)
        ws_id = _extract_workspace_id(ws)
        pinned_top = self.herdr.workspace_move(ws_id, insert_index=0) if ws_id else False
        board_pane = _extract_pane_id(ws)
        if board_pane:
            self.herdr.pane_run(board_pane, self._hq_command("watch"))
        payload = {
            "action": "worker_started",
            "role": "worker",
            "master": self.fleet_config.master,
            "workspace_id": ws_id,
            "board_pane": board_pane,
            "pinned_top": pinned_top,
        }
        self.ledger.record_event("factory_up", payload)
        return dict(payload)

    def _find_existing_proactive(self) -> tuple[str | None, str | None]:
        ws_id: str | None = None
        agent_ws: str | None = None
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return None, None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == "factory-proactive" and ws.get("workspace_id"):
                    ws_id = str(ws["workspace_id"])
                    break
        except Exception:
            pass
        try:
            for ag in self.herdr.agent_list():
                if not isinstance(ag, dict):
                    continue
                if str(ag.get("name") or "").strip().lower() == "proactive":
                    agent_ws = str(ag.get("workspace_id") or "")
                    break
        except Exception:
            pass
        return ws_id, agent_ws

    def _launch_proactive_in_pane(
        self,
        pane_id: str,
        settings_path: Path,
        *,
        resume_session_id: str | None = None,
    ) -> bool:
        cfg = self._explicit_proactive_config or load_proactive_config()
        prompt_path = self.prompts_dir / "proactive.md"
        kind = os.environ.get("FACTORY_PROACTIVE_KIND", "").strip() or "agy"
        effort = model_effort_for(cfg.model, default="high")
        if kind == "agy":
            args = _build_agy_pane_args(
                model=cfg.model,
                effort=effort,
                settings_path=settings_path,
                add_dir_args=[
                    "--add-dir",
                    str(self.prompts_dir.parent),
                    "--add-dir",
                    str(Path.home() / ".herdr/worktrees"),
                ],
                log_file=self._agy_pane_log_path("proactive"),
            )
            args = build_agy_resume_args(args, resume_session_id, agy_home=self._agy_home())
        else:
            args = []
        resumed = "--resume" in args
        blocked = False
        try:
            self.herdr.agent_start("proactive", kind=kind, pane_id=pane_id, args=args or None)
        except HerdrError as exc:
            err_text = f"{exc} {exc.stderr}".lower()
            if "agent_not_ready" in err_text or "blocked during startup" in err_text:
                blocked = True
                pro_st = self._pane_agy_bootstrap_status(pane_id, expected_model=cfg.model)
                self._record_agy_startup_error(
                    None,
                    role="proactive",
                    pane_id=pane_id,
                    error_kind=self._classify_bootstrap_error_kind(pro_st, default="startup_blocked"),
                    status_dict=pro_st,
                    expected_model=cfg.model,
                    recovered=False,
                    excerpt=str(pro_st.get("excerpt") or f"{exc} {exc.stderr}").strip()[:500],
                    meta={"source": "launch_proactive"},
                )
            else:
                raise
        if not blocked and not resumed:
            startup_prompt = (
                f"Load role instructions from {prompt_path}. "
                f"Standing policy mode={cfg.mode}, auto_spawn_label={cfg.auto_spawn_label}, max_auto_lanes={cfg.max_auto_lanes}. "
                "Wait for PROACTIVE_DIGEST packets from factory-ctl or direct operator requests."
            )
            self.herdr.agent_prompt("proactive", startup_prompt, wait=False)
            self._record_singleton_prompt("proactive")
        return blocked

    def up_proactive(self, hq_cwd: str | Path | None = None) -> dict[str, Any]:
        """Ensure the singleton `factory-proactive` Herdr space and `proactive` agent are running."""
        hq_dir = Path(hq_cwd or Path.home() / ".local/state/factory").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        cwd = str(hq_dir)
        settings_path = self._write_proactive_settings(hq_dir)
        existing_ws, existing_agent_ws = self._find_existing_proactive()
        if existing_ws:
            if not existing_agent_ws:
                try:
                    panes = self.herdr.pane_list(existing_ws)
                except Exception:
                    panes = []
                if panes and isinstance(panes[0], dict) and panes[0].get("pane_id"):
                    pane_id = str(panes[0]["pane_id"])
                    resume_sid = self._resolve_singleton_resume_session("proactive", pane_id=pane_id)
                    blocked = self._launch_proactive_in_pane(pane_id, settings_path, resume_session_id=resume_sid)
                    payload = {
                        "action": "recovered_proactive",
                        "workspace_id": existing_ws,
                        "proactive_pane": pane_id,
                        "proactive_settings": str(settings_path),
                        "proactive_blocked": blocked,
                    }
                    self.ledger.record_event("proactive_up", payload)
                    return payload
            return {
                "action": "already_running",
                "workspace_id": existing_ws,
                "proactive_settings": str(settings_path),
            }
        ws = self.herdr.workspace_create("factory-proactive", cwd=cwd, focus=False)
        ws_id = _extract_workspace_id(ws)
        pane_id = _extract_pane_id(ws)
        blocked = False
        if pane_id:
            blocked = self._launch_proactive_in_pane(pane_id, settings_path)
        payload = {
            "action": "started",
            "workspace_id": ws_id,
            "proactive_pane": pane_id,
            "proactive_settings": str(settings_path),
            "proactive_blocked": blocked,
        }
        self.ledger.record_event("proactive_up", payload)
        return payload

    def _find_existing_decisions(self) -> str | None:
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == "factory-decisions" and ws.get("workspace_id"):
                    return str(ws["workspace_id"])
        except Exception:
            pass
        return None

    def up_decisions(self, hq_cwd: str | Path | None = None, *, focus: bool = True) -> dict[str, Any]:
        """Ensure the singleton `factory-decisions` Herdr space running `factory-ctl decide --watch` is up."""
        hq_dir = Path(hq_cwd or Path.home() / ".local/state/factory").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        cwd = str(hq_dir)
        existing_ws = self._find_existing_decisions()
        if existing_ws:
            if focus:
                try:
                    self.herdr.workspace_focus(existing_ws)
                except Exception:
                    pass
            try:
                panes = self.herdr.pane_list(existing_ws)
            except Exception:
                panes = []
            for p in panes:
                if not isinstance(p, dict) or not p.get("pane_id"):
                    continue
                if p.get("agent") or p.get("agent_status"):
                    continue
                pid = str(p["pane_id"])
                if self._is_pane_explicitly_shell(pid):
                    self.herdr.pane_run(pid, self._hq_command("decide --watch"))
                    return {
                        "action": "revived",
                        "workspace_id": existing_ws,
                        "decisions_pane": pid,
                    }
                break
            return {
                "action": "already_running",
                "workspace_id": existing_ws,
            }
        ws = self.herdr.workspace_create("factory-decisions", cwd=cwd, focus=focus)
        ws_id = _extract_workspace_id(ws)
        pinned = False
        if ws_id:
            try:
                existing_hq, _ = self._find_existing_hq()
                pinned = self.herdr.workspace_move(ws_id, insert_index=1 if existing_hq else 0)
            except Exception:
                pinned = False
        pane_id = _extract_pane_id(ws)
        if pane_id:
            self.herdr.pane_run(pane_id, self._hq_command("decide --watch"))
        payload = {
            "action": "started",
            "workspace_id": ws_id,
            "decisions_pane": pane_id,
            "pinned": pinned,
        }
        self.ledger.record_event("decisions_up", payload)
        return payload

    def _find_existing_deployments(self) -> str | None:
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == "factory-deployments" and ws.get("workspace_id"):
                    return str(ws["workspace_id"])
        except Exception:
            pass
        return None

    def _ensure_deployments_visible_for_release(self) -> bool:
        """Best-effort single-shot background open of `factory-deployments` when active releases exist."""
        if self.dry_run or self._deployments_auto_opened:
            return False
        if not self.herdr.is_inside_herdr():
            return False
        try:
            if not self.releases._get_releases_config().auto_open_deployments:
                return False
        except Exception:
            return False
        existing_hq, _ = self._find_existing_hq()
        if not existing_hq:
            return False
        if self._find_existing_deployments() is not None:
            self._deployments_auto_opened = True
            return False
        self._deployments_auto_opened = True
        try:
            self.up_deployments(focus=False)
            return True
        except Exception:
            return False

    def up_deployments(self, hq_cwd: str | Path | None = None, *, focus: bool = True) -> dict[str, Any]:
        """Ensure the singleton `factory-deployments` Herdr space running `factory-ctl deployments --watch` is up."""
        hq_dir = Path(hq_cwd or Path.home() / ".local/state/factory").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        cwd = str(hq_dir)
        existing_ws = self._find_existing_deployments()
        if existing_ws:
            if focus:
                try:
                    self.herdr.workspace_focus(existing_ws)
                except Exception:
                    pass
            try:
                panes = self.herdr.pane_list(existing_ws)
            except Exception:
                panes = []
            for p in panes:
                if not isinstance(p, dict) or not p.get("pane_id"):
                    continue
                if p.get("agent") or p.get("agent_status"):
                    continue
                pid = str(p["pane_id"])
                if self._is_pane_explicitly_shell(pid):
                    self.herdr.pane_run(pid, self._hq_command("deployments --watch"))
                    return {
                        "action": "revived",
                        "workspace_id": existing_ws,
                        "deployments_pane": pid,
                    }
                break
            return {
                "action": "already_running",
                "workspace_id": existing_ws,
            }
        ws = self.herdr.workspace_create("factory-deployments", cwd=cwd, focus=focus)
        ws_id = _extract_workspace_id(ws)
        pinned = False
        if ws_id:
            try:
                existing_hq, _ = self._find_existing_hq()
                existing_dec = self._find_existing_decisions()
                idx = (1 if existing_hq else 0) + (1 if existing_dec else 0)
                pinned = self.herdr.workspace_move(ws_id, insert_index=idx)
            except Exception:
                pinned = False
        pane_id = _extract_pane_id(ws)
        if pane_id:
            self.herdr.pane_run(pane_id, self._hq_command("deployments --watch"))
        payload = {
            "action": "started",
            "workspace_id": ws_id,
            "deployments_pane": pane_id,
            "pinned": pinned,
        }
        self.ledger.record_event("deployments_up", payload)
        return payload

    def _notify_kube_escalation(self, title: str, body: str) -> None:
        if not self.dry_run:
            try:
                self.herdr.notification_show(title, body=body, sound="request")
            except Exception:
                pass
            self.record_escalation(title, body=body, sound="request", source="kube_watch")

    def _get_fleet_snapshots_for_thinker(self) -> list[RemoteHostSnapshot]:
        return list(self._fleet_snapshots)

    def _agy_watch_remote_hosts(self) -> list[tuple[str, str]]:
        snaps = list(self._fleet_snapshots)
        if not snaps:
            fleet_cfg = self._explicit_fleet_config or load_fleet_config()
            if fleet_cfg.role == "master" or fleet_cfg.machines:
                try:
                    snaps = collect_fleet_snapshots(fleet_config=fleet_cfg)
                except Exception:
                    snaps = []
        return [(snap.machine, snap.agy_version) for snap in snaps if snap.ok and snap.agy_version]

    def _agy_watch_remote_smoke(self, machine: str) -> dict[str, Any]:
        cfg = self._explicit_agy_watch_config or load_agy_watch_config()
        payload = run_remote_factory_json(
            machine,
            ["agy-smoke", "--model", cfg.smoke_model, "--timeout", str(int(cfg.smoke_timeout_s)), "--json"],
            timeout_s=max(30.0, cfg.smoke_timeout_s + 20.0),
        )
        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected remote agy-smoke response from {machine}")
        return payload

    def _current_agy_version(self) -> str:
        now = time.monotonic()
        if self._cached_agy_version and (now - self._cached_agy_version_at) < 300.0:
            return self._cached_agy_version
        try:
            ver = str(probe_agy_version() or "").strip()
        except Exception:
            ver = ""
        if ver:
            self._cached_agy_version = ver
            self._cached_agy_version_at = now
        return ver or self._cached_agy_version

    @staticmethod
    def _classify_bootstrap_error_kind(
        status: Mapping[str, Any] | None,
        *,
        default: str = "bootstrap_stalled",
    ) -> str:
        st = status or {}
        if st.get("model_mismatch"):
            return "model_mismatch"
        if st.get("model_permanently_failed"):
            if st.get("network_timeouts"):
                return "network_timeout"
            if st.get("eligibility_errors"):
                return "eligibility_network_error"
            return "model_permanently_failed"
        if st.get("auto_mode") == "missing":
            return "auto_mode_missing"
        if st.get("eligibility_errors"):
            return "eligibility_network_error"
        if st.get("network_timeouts"):
            return "network_timeout"
        return default

    def _record_agy_startup_error(
        self,
        lane: LaneRecord | None,
        *,
        role: str = "",
        pane_id: str = "",
        error_kind: str = "startup_blocked",
        status_dict: Mapping[str, Any] | None = None,
        expected_model: str = "",
        recovered: bool = False,
        attempts: int = 1,
        err_sig: str = "",
        excerpt: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        st = status_dict or {}
        final_excerpt = str(excerpt or st.get("excerpt") or "").strip()[:500]
        try:
            self.ledger.record_agy_startup_error(
                error_kind=error_kind,
                machine=self.fleet_config.resolved_host_name(),
                agy_version=self._current_agy_version(),
                lane_id=lane.lane_id if lane is not None else None,
                issue_id=lane.issue_id if lane is not None else "",
                repo_name=lane.repo_name if lane is not None else "",
                stage=lane.stage if lane is not None else "",
                role=role,
                pane_id=pane_id,
                expected_model=expected_model,
                propagated_model_label=str(st.get("propagated_model_label") or ""),
                model_flag_failed=int(st.get("model_flag_failed") or 0),
                model_resolution_errors=int(st.get("model_resolution_errors") or 0),
                network_timeouts=int(st.get("network_timeouts") or 0),
                ccpa_fallback=bool(st.get("ccpa_fallback")),
                recovered=recovered,
                attempts=attempts,
                err_sig=err_sig,
                log_path=str(st.get("log_path") or ""),
                excerpt=final_excerpt,
                meta=meta,
            )
        except Exception:
            pass

    def _resolve_agy_startup_errors(
        self,
        lane_id: str | None,
        *,
        role: str | None = None,
        pane_id: str | None = None,
        error_kinds: Sequence[str] | None = _RECOVERABLE_STARTUP_ERROR_KINDS,
        resolved_by: str = "",
    ) -> int:
        if not lane_id:
            return 0
        try:
            return int(
                self.ledger.resolve_agy_startup_errors(
                    lane_id=lane_id,
                    role=role,
                    pane_id=pane_id,
                    error_kinds=error_kinds,
                    resolved_by=resolved_by,
                )
            )
        except Exception:
            return 0

    def _agy_watch_startup_errors(self, since: float, *, include_remote: bool = True) -> list[AgyStartupErrorRecord]:
        local_host = self.fleet_config.resolved_host_name()
        combined: list[AgyStartupErrorRecord] = []
        seen: set[tuple[str, str]] = set()
        for rec in self.ledger.list_agy_startup_errors(since=since, limit=500):
            host = rec.machine or local_host
            key = (host, rec.error_id)
            if key in seen:
                continue
            seen.add(key)
            if not rec.machine and local_host:
                rec = replace(rec, machine=local_host)
            combined.append(rec)
        if not include_remote:
            combined.sort(key=lambda r: r.created_at, reverse=True)
            return combined
        snaps = list(self._fleet_snapshots)
        if not snaps:
            fleet_cfg = self._explicit_fleet_config or load_fleet_config()
            if fleet_cfg.role == "master" or fleet_cfg.machines:
                try:
                    snaps = collect_fleet_snapshots(fleet_config=fleet_cfg)
                except Exception:
                    snaps = []
        for snap in snaps:
            if not snap.ok:
                continue
            for rec in snap.agy_startup_errors:
                if rec.created_at < since:
                    continue
                host = rec.machine or snap.machine
                key = (host, rec.error_id)
                if key in seen:
                    continue
                seen.add(key)
                if not rec.machine:
                    rec = replace(rec, machine=snap.machine)
                combined.append(rec)
        combined.sort(key=lambda r: r.created_at, reverse=True)
        return combined

    def _record_async_watcher_error(
        self,
        watcher: str,
        error: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        now = time.time()
        msg = str(error or "unknown error").strip()
        if len(msg) > 500:
            msg = msg[:497] + "..."
        payload: dict[str, Any] = {
            "watcher": watcher,
            "error": msg,
            "ts": now,
        }
        if extra:
            for k, v in extra.items():
                if k not in payload:
                    payload[k] = v
        with self._watcher_state_lock:
            self._last_watcher_errors[watcher] = dict(payload)
        try:
            sys.stderr.write(f"[factory-watch] {watcher} error: {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass
        if not self.dry_run and not getattr(self.ledger, "read_only", False):
            try:
                self.ledger.record_event(f"{watcher}_error", payload)
            except Exception:
                pass

    def _maybe_kick_agy_watch_async(self) -> bool:
        cfg = self._explicit_agy_watch_config or load_agy_watch_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._agy_watch_thread is not None and self._agy_watch_thread.is_alive():
            return False
        now = float(self.agy_watcher.now_fn())
        local_due = (now - self.agy_watcher._last_local_poll_at) >= cfg.local_poll_interval_s
        upstream_due = cfg.check_upstream and (now - self.agy_watcher._last_upstream_poll_at) >= cfg.upstream_poll_interval_s
        if not local_due and not upstream_due:
            return False

        def _runner() -> None:
            try:
                res = self.tick_agy_watch()
                if isinstance(res, Mapping) and (res.get("ok") is False or res.get("errors")):
                    err = str(res.get("error") or "; ".join(str(e) for e in (res.get("errors") or [])[:3]))
                    self._record_async_watcher_error("agy_watch", err or "tick_failed")
            except Exception as exc:
                self._record_async_watcher_error("agy_watch", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-agy-watch", daemon=True)
        self._agy_watch_thread = t
        t.start()
        return True

    def tick_agy_watch(
        self,
        *,
        force: bool = False,
        dry_run: bool = False,
        check_upstream: bool | None = None,
        run_smoke_now: bool = False,
        skip_network: bool = False,
    ) -> dict[str, Any]:
        """Run one bounded AGY version-bump & compatibility smoke watch tick."""
        cfg = self._explicit_agy_watch_config or load_agy_watch_config()
        self.agy_watch_config = cfg
        return self.agy_watcher.tick(
            cfg_override=cfg,
            force=force,
            dry_run=dry_run or self.dry_run,
            check_upstream=check_upstream,
            run_smoke_now=run_smoke_now,
            skip_network=skip_network,
        )

    def _maybe_kick_jev_watch_async(self) -> bool:
        cfg = self._explicit_jev_watch_config or load_jev_watch_config()
        if not cfg.enabled or cfg.effective_paused:
            return False
        if self._jev_watch_thread is not None and self._jev_watch_thread.is_alive():
            return False
        if self._explicit_jev_watch_config is not None and isinstance(self.jev_watcher, JevWatcher):
            self.jev_watcher._config = self._explicit_jev_watch_config
        if not self.jev_watcher.is_poll_due():
            return False

        def _runner() -> None:
            try:
                res = self.tick_jev_watch()
                if isinstance(res, Mapping) and (res.get("ok") is False or res.get("errors")):
                    err = str(res.get("error") or "; ".join(str(e) for e in (res.get("errors") or [])[:3]))
                    self._record_async_watcher_error("jev_watch", err or "tick_failed")
            except Exception as exc:
                self._record_async_watcher_error("jev_watch", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-jev-watch", daemon=True)
        self._jev_watch_thread = t
        t.start()
        return True

    def tick_jev_watch(self, *, force: bool = False) -> dict[str, Any]:
        """Run one bounded TypeSafe Jev model-pin, deprecation, and release watch tick."""
        cfg = self._explicit_jev_watch_config or load_jev_watch_config()
        self.jev_watch_config = cfg
        if self._explicit_jev_watch_config is not None and isinstance(self.jev_watcher, JevWatcher):
            self.jev_watcher._config = self._explicit_jev_watch_config
        return self.jev_watcher.tick(force=force)

    def _maybe_kick_thinker_watch_async(self) -> bool:
        cfg = self._explicit_thinker_watch_config or load_thinker_watch_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._thinker_watch_thread is not None and self._thinker_watch_thread.is_alive():
            return False
        now = float(self.thinker_watcher.now_fn())
        if self.thinker_watcher._last_poll_at > 0 and (now - self.thinker_watcher._last_poll_at) < cfg.poll_interval_s:
            return False

        def _runner() -> None:
            try:
                res = self.tick_thinker_watch()
                if isinstance(res, Mapping):
                    errors_list = list(res.get("errors") or [])
                    if res.get("ok") is False or errors_list:
                        err = str(res.get("error") or "; ".join(str(e) for e in errors_list[:3]))
                        self._record_async_watcher_error(
                            "thinker_watch",
                            err or "tick_failed",
                            extra={
                                "errors_count": len(errors_list),
                                "worker_id": str(res.get("worker_id") or ""),
                            },
                        )
                    elif not res.get("skipped"):
                        work_counts = {
                            "organized": len(res.get("organized") or ()),
                            "analyzed": len(res.get("analyzed") or ()),
                            "bead_actions": len(res.get("bead_actions") or ()),
                            "progress_synced": len(res.get("progress_synced") or ()),
                            "sync_reconciled": len(res.get("sync_reconciled") or ()),
                        }
                        if any(work_counts.values()) and not self.dry_run and not getattr(self.ledger, "read_only", False):
                            try:
                                self.ledger.record_event(
                                    "thinker_watch_tick",
                                    {
                                        "worker_id": str(res.get("worker_id") or ""),
                                        **work_counts,
                                    },
                                )
                            except Exception:
                                pass
            except Exception as exc:
                self._record_async_watcher_error("thinker_watch", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-thinker-watch", daemon=True)
        self._thinker_watch_thread = t
        t.start()
        return True

    def _maybe_kick_niche_researcher_async(self) -> bool:
        cfg = self._explicit_niche_researcher_config or load_niche_researcher_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._niche_researcher_thread is not None and self._niche_researcher_thread.is_alive():
            return False
        now = float(self.niche_researcher.now_fn())
        wake_pending = self.niche_researcher.has_pending_wake(cfg)
        if (
            not wake_pending
            and self.niche_researcher._last_poll_at > 0
            and (now - self.niche_researcher._last_poll_at) < cfg.poll_interval_s
        ):
            return False

        def _runner() -> None:
            try:
                res = self.tick_niche_researcher()
                if isinstance(res, Mapping):
                    if res.get("ok") is False:
                        self._record_async_watcher_error(
                            "niche_researcher",
                            str(res.get("error") or "tick_failed"),
                            extra={"job_id": str(res.get("job_id") or "")},
                        )
                    elif not res.get("skipped") and not self.dry_run and not getattr(self.ledger, "read_only", False):
                        try:
                            crawl_tel = res.get("crawl_telemetry")
                            is_ct = isinstance(crawl_tel, Mapping)
                            self.ledger.record_event(
                                "niche_researcher_tick",
                                {
                                    "job_id": str(res.get("job_id") or ""),
                                    "region_code": str(res.get("region_code") or ""),
                                    "opportunities_created": int(res.get("opportunities_created") or 0),
                                    "signals_crawled": int(
                                        crawl_tel.get("signals_crawled")
                                        if is_ct and crawl_tel.get("signals_crawled") is not None
                                        else (res.get("signals_crawled") or 0)
                                    ),
                                    "sources_ok_count": int(
                                        crawl_tel.get("sources_ok_count")
                                        if is_ct and crawl_tel.get("sources_ok_count") is not None
                                        else len(res.get("sources_ok") or ())
                                    ),
                                    "crawl_errors_count": int(
                                        crawl_tel.get("crawl_errors_count")
                                        if is_ct and crawl_tel.get("crawl_errors_count") is not None
                                        else len(res.get("crawl_errors") or ())
                                    ),
                                    "source_health": str(crawl_tel.get("source_health") or "") if is_ct else "",
                                },
                            )
                        except Exception:
                            pass
            except Exception as exc:
                self._record_async_watcher_error("niche_researcher", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-niche-researcher", daemon=True)
        self._niche_researcher_thread = t
        t.start()
        return True

    def _maybe_kick_wiki_hub_async(self) -> bool:
        if self._wiki_hub_thread is not None and self._wiki_hub_thread.is_alive():
            return False
        self._refresh_fleet_config()
        fleet_cfg = self.fleet_config
        cfg = load_wiki_config()
        mono_now = time.monotonic()
        if fleet_cfg.is_worker() and fleet_cfg.master:
            if self._wiki_last_relay > 0.0 and (mono_now - self._wiki_last_relay) < 30.0:
                return False
            if not self.ledger.list_wiki_queue(status="pending_relay", limit=1):
                return False
        else:
            sync_due = self._wiki_last_sync == 0.0 or (mono_now - self._wiki_last_sync) >= cfg.sync_interval_s
            has_pending = self.ledger.has_due_wiki_queue_work(include_transient_heal=True)
            if not sync_due and not has_pending:
                return False

        def _runner() -> None:
            try:
                res = self.tick_wiki_hub()
                if isinstance(res, Mapping) and res.get("ok") is False:
                    proc = res.get("process")
                    err = ""
                    if isinstance(proc, Mapping):
                        err = str(proc.get("error") or proc.get("reason") or "")
                    self._record_async_watcher_error("wiki_hub", err or "tick_failed")
            except Exception as exc:
                self._record_async_watcher_error("wiki_hub", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-wiki-hub", daemon=True)
        self._wiki_hub_thread = t
        t.start()
        return True

    def sync_git_freshness_alerts(
        self,
        *,
        fetch: bool = False,
        auto_pull: bool | None = None,
        auto_heal: str | bool | None = None,
        auto_heal_min_age_s: float | None = None,
        repos: Sequence[str | Path | tuple[str, Path]] | None = None,
        wiki_dir: str | Path | None = None,
        dotfiles_sync_fn: Callable[[Path], Mapping[str, Any]] | None = None,
        offline_alert_threshold: int | None = None,
    ) -> dict[str, Any]:
        """Probe ~/dotfiles, ~/ansible, ~/code/*, and wiki; auto-pull safe FF updates, losslessly heal stale diverged repos, and alert only on breaking states."""
        self._git_freshness_last_check = time.monotonic()
        if auto_pull is None:
            raw_ap = os.environ.get("FACTORY_GIT_AUTO_PULL", "1").strip().lower()
            eff_auto_pull = raw_ap not in ("0", "false", "no", "off")
        else:
            eff_auto_pull = bool(auto_pull)

        if auto_heal is None:
            raw_ah = os.environ.get("FACTORY_GIT_AUTO_HEAL", "backup_diverged_stale").strip().lower()
        elif isinstance(auto_heal, bool):
            raw_ah = "backup_diverged_stale" if auto_heal else "off"
        else:
            raw_ah = str(auto_heal).strip().lower()
        if raw_ah in ("0", "false", "no", "off", ""):
            eff_auto_heal = "off"
        elif raw_ah == "all":
            eff_auto_heal = "all"
        else:
            eff_auto_heal = "backup_diverged_stale"

        if auto_heal_min_age_s is None:
            raw_age = os.environ.get("FACTORY_GIT_AUTO_HEAL_MIN_AGE_S", "").strip()
            try:
                eff_auto_heal_min_age_s = max(0.0, float(raw_age)) if raw_age else DEFAULT_GIT_AUTO_HEAL_MIN_AGE_S
            except ValueError:
                eff_auto_heal_min_age_s = DEFAULT_GIT_AUTO_HEAL_MIN_AGE_S
        else:
            eff_auto_heal_min_age_s = max(0.0, float(auto_heal_min_age_s))

        if offline_alert_threshold is None:
            raw_thresh = os.environ.get("FACTORY_GIT_FRESHNESS_OFFLINE_ALERT_THRESHOLD", "3").strip()
            try:
                eff_offline_threshold = max(1, int(raw_thresh))
            except ValueError:
                eff_offline_threshold = 3
        else:
            eff_offline_threshold = max(1, int(offline_alert_threshold))

        raw_entries = probe_local_repo_freshness(
            repos=repos,
            wiki_dir=wiki_dir,
            fetch=fetch,
            fetch_timeout=DEFAULT_GIT_FETCH_TIMEOUT_S,
        )

        dotfiles_post_pull_pending = False
        try:
            for existing_al in self.ledger.list_alerts(open_only=True):
                if existing_al.dedupe_key == "hq:git_freshness:dotfiles" and existing_al.source == "git_freshness":
                    al_title = str(existing_al.title or "")
                    if "(stow_conflict)" in al_title or "(post_pull_failed)" in al_title:
                        dotfiles_post_pull_pending = True
                        break
        except Exception:
            dotfiles_post_pull_pending = False

        try:
            real_dotfiles_path = (Path.home() / "dotfiles").resolve()
        except OSError:
            real_dotfiles_path = Path.home() / "dotfiles"

        def _is_dotfiles(entry: RepoFreshness) -> bool:
            return entry.repo_name == "dotfiles" or Path(entry.repo_path).name == "dotfiles"

        def _is_wiki(entry: RepoFreshness) -> bool:
            return entry.repo_name == "wiki" or Path(entry.repo_path).name == "linroot-wiki-code"

        def _dotfiles_units_changed(repo_dir: Path, before_sha: str) -> bool:
            if not before_sha:
                return False
            try:
                proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_dir),
                        "diff",
                        "--name-only",
                        f"{before_sha}..HEAD",
                        "--",
                        "factory/.config/systemd/user/",
                    ],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
                    timeout=5.0,
                    check=False,
                )
                return proc.returncode == 0 and bool((proc.stdout or "").strip())
            except (OSError, subprocess.SubprocessError):
                return False

        def _make_default_dotfiles_sync(before_sha: str) -> Callable[[Path], Mapping[str, Any]]:
            def _sync(repo_dir: Path) -> Mapping[str, Any]:
                from .fleet import sync_local_dotfiles

                units_changed = _dotfiles_units_changed(repo_dir, before_sha)
                return sync_local_dotfiles(repo_dir=repo_dir, pull=False, ensure_services=units_changed)

            return _sync

        final_entries: list[RepoFreshness] = []
        pull_results: list[RepoPullResult] = []
        healed_results: list[RepoHealResult] = []
        result_by_path: dict[str, RepoPullResult] = {}
        streaks_by_path: dict[str, int] = {}

        for entry in raw_entries:
            with self._watcher_state_lock:
                if entry.is_offline:
                    streak = self._git_freshness_offline_streaks.get(entry.repo_path, 0) + 1
                    self._git_freshness_offline_streaks[entry.repo_path] = streak
                else:
                    self._git_freshness_offline_streaks.pop(entry.repo_path, None)
                    streak = 0
            streaks_by_path[entry.repo_path] = streak

            if eff_auto_pull:
                is_df = _is_dotfiles(entry)
                is_wk = _is_wiki(entry)
                post_fn: Callable[[Path], Mapping[str, Any]] | None = None
                if is_df:
                    if dotfiles_sync_fn is not None:
                        post_fn = dotfiles_sync_fn
                    else:
                        try:
                            entry_resolved = Path(entry.repo_path).resolve()
                        except OSError:
                            entry_resolved = Path(entry.repo_path)
                        if entry_resolved == real_dotfiles_path:
                            post_fn = _make_default_dotfiles_sync(entry.local_default_sha or entry.head_sha)

                wiki_lock_acquired = False
                wiki_writer_lock_acquired = False
                skip_reason = ""
                if is_wk and entry.is_behind:
                    try:
                        wiki_lock_acquired, _holder = self.ledger.acquire_lock("wiki", holder="git_freshness")
                        if not wiki_lock_acquired:
                            skip_reason = "wiki_locked"
                        else:
                            wiki_writer_lock_acquired, _wholder = self.ledger.acquire_lock(
                                "wiki_writer", holder="git_freshness"
                            )
                            if not wiki_writer_lock_acquired:
                                skip_reason = "wiki_locked"
                                try:
                                    self.ledger.release_lock("wiki", holder="git_freshness")
                                except Exception:
                                    pass
                                wiki_lock_acquired = False
                    except Exception:
                        skip_reason = "wiki_locked"
                        if wiki_lock_acquired:
                            try:
                                self.ledger.release_lock("wiki", holder="git_freshness")
                            except Exception:
                                pass
                            wiki_lock_acquired = False
                try:
                    pull_res = auto_pull_repo(
                        entry,
                        skip_reason=skip_reason,
                        post_pull_fn=post_fn,
                        force_post_pull=bool(is_df and dotfiles_post_pull_pending),
                    )
                finally:
                    if wiki_writer_lock_acquired:
                        try:
                            self.ledger.release_lock("wiki_writer", holder="git_freshness")
                        except Exception:
                            pass
                    if wiki_lock_acquired:
                        try:
                            self.ledger.release_lock("wiki", holder="git_freshness")
                        except Exception:
                            pass
                if (
                    eff_auto_heal != "off"
                    and not is_df
                    and not is_wk
                    and pull_res.breaking
                    and not entry.is_offline
                ):
                    heal_res: RepoHealResult | None = None
                    if (
                        pull_res.reason == "diverged"
                        and entry.current_branch
                        and entry.current_branch == entry.default_branch
                        and not entry.dirty
                    ):
                        head_ts = git_head_commit_timestamp(Path(entry.repo_path))
                        if head_ts is not None and (time.time() - head_ts) >= eff_auto_heal_min_age_s:
                            heal_res = heal_repo(
                                entry,
                                backup_diverged=True,
                                stash_conflicts=False,
                            )
                    elif eff_auto_heal == "all" and pull_res.reason == "dirty_conflict":
                        heal_res = heal_repo(
                            entry,
                            backup_diverged=False,
                            stash_conflicts=True,
                        )
                    if heal_res is not None and heal_res.action in ("healed", "pulled"):
                        healed_results.append(heal_res)
                        pull_res = RepoPullResult(
                            repo_name=entry.repo_name,
                            repo_path=entry.repo_path,
                            default_branch=entry.default_branch,
                            current_branch=entry.current_branch,
                            action="pulled",
                            breaking=False,
                            reason=heal_res.reason,
                            detail=heal_res.detail,
                            before_sha=heal_res.before_sha,
                            after_sha=heal_res.after_sha,
                            behind_before=entry.behind_count,
                            ahead_before=entry.ahead_count,
                            dirty=heal_res.freshness.dirty,
                            freshness=heal_res.freshness,
                        )
                if entry.is_offline and streak >= eff_offline_threshold:
                    pull_res = RepoPullResult(
                        repo_name=entry.repo_name,
                        repo_path=entry.repo_path,
                        default_branch=entry.default_branch,
                        current_branch=entry.current_branch,
                        action="failed",
                        breaking=True,
                        reason="offline_persistent",
                        detail=f"fetch failed {streak} consecutive times: {entry.fetch_error or 'offline'}",
                        before_sha=pull_res.before_sha,
                        after_sha=pull_res.after_sha,
                        behind_before=entry.behind_count,
                        ahead_before=entry.ahead_count,
                        dirty=entry.dirty,
                        freshness=entry,
                    )
                pull_results.append(pull_res)
                result_by_path[entry.repo_path] = pull_res
                final_entries.append(pull_res.freshness)
            else:
                final_entries.append(entry)

        summary = summarize_repo_freshness(final_entries, pull_results=pull_results)
        pulled_results = [r for r in pull_results if r.action == "pulled"]
        if pulled_results:
            try:
                self.ledger.record_event(
                    "git_freshness_auto_pulled",
                    {
                        "count": len(pulled_results),
                        "repos": [
                            {
                                "repo_name": r.repo_name,
                                "repo_path": r.repo_path,
                                "default_branch": r.default_branch,
                                "before_sha": r.before_sha,
                                "after_sha": r.after_sha,
                                "behind_before": r.behind_before,
                                "detail": r.detail,
                            }
                            for r in pulled_results
                        ],
                    },
                )
            except Exception:
                pass
        if healed_results:
            try:
                self.ledger.record_event(
                    "git_freshness_healed",
                    {
                        "count": len(healed_results),
                        "repos": [
                            {
                                "repo_name": r.repo_name,
                                "repo_path": r.repo_path,
                                "action": r.action,
                                "reason": r.reason,
                                "before_sha": r.before_sha,
                                "after_sha": r.after_sha,
                                "actions_taken": list(r.actions_taken),
                                "stash_ref": r.stash_ref,
                                "backup_branch": r.backup_branch,
                                "backup_sha": r.backup_sha,
                            }
                            for r in healed_results
                        ],
                    },
                )
            except Exception:
                pass

        alerts_opened = 0
        alerts_resolved = 0

        dotfiles_entry = next((e for e in final_entries if _is_dotfiles(e)), None)
        wiki_entry = next((e for e in final_entries if _is_wiki(e)), None)

        def _needs_manual_alert(entry: RepoFreshness) -> tuple[bool, str, str]:
            if eff_auto_pull:
                pr = result_by_path.get(entry.repo_path)
                if pr is not None and pr.breaking:
                    return (True, pr.reason or "pull_failed", pr.detail or entry.summary_label())
                return (False, "", "")
            streak = streaks_by_path.get(entry.repo_path, 0)
            if entry.is_offline and streak < eff_offline_threshold:
                return (False, "", "")
            if entry.needs_attention:
                return (True, entry.status, entry.fetch_error or entry.summary_label())
            return (False, "", "")

        def _was_pulled(entry: RepoFreshness | None) -> bool:
            if entry is None:
                return False
            pr = result_by_path.get(entry.repo_path)
            return pr is not None and pr.action == "pulled"

        if dotfiles_entry is not None:
            df_alert, df_reason, df_detail = _needs_manual_alert(dotfiles_entry)
        else:
            df_alert, df_reason, df_detail = (False, "", "")

        if dotfiles_entry is not None and df_alert:
            if eff_auto_pull:
                title = f"dotfiles auto-pull blocked ({df_reason})"
                body = (
                    f"Automatic fast-forward pull of {dotfiles_entry.repo_path} "
                    f"({dotfiles_entry.default_branch}) was blocked ({df_reason}): {df_detail}. "
                    "Resolve the conflict or divergence, then run git pull --ff-only + stow or "
                    "`factory-ctl fleet sync-dotfiles`."
                )
            else:
                title = f"dotfiles primary checkout {dotfiles_entry.summary_label()}"
                body = (
                    f"Primary checkout {dotfiles_entry.repo_path} ({dotfiles_entry.default_branch}) is "
                    f"{dotfiles_entry.summary_label()} vs {dotfiles_entry.remote}/{dotfiles_entry.default_branch}. "
                    "Auto-pull is disabled; run git pull + stow or `factory-ctl fleet sync-dotfiles`."
                )
                if dotfiles_entry.fetch_error:
                    body = f"{body} (fetch_error={dotfiles_entry.fetch_error})"
            _, created = self.ledger.open_alert(
                title,
                body=body,
                source="git_freshness",
                repo="dotfiles",
                repo_path=dotfiles_entry.repo_path,
                dedupe_key="hq:git_freshness:dotfiles",
            )
            if created:
                alerts_opened += 1
        elif dotfiles_entry is not None or repos is None:
            alerts_resolved += self.ledger.resolve_alerts(
                dedupe_key="hq:git_freshness:dotfiles",
                source="git_freshness",
                resolved_by="git_freshness_auto_pulled" if _was_pulled(dotfiles_entry) else "git_freshness_clean",
            )

        if wiki_entry is not None:
            wk_alert, wk_reason, wk_detail = _needs_manual_alert(wiki_entry)
        else:
            wk_alert, wk_reason, wk_detail = (False, "", "")

        if wiki_entry is not None and wk_alert:
            if eff_auto_pull:
                title = f"wiki auto-pull blocked ({wk_reason})"
                body = (
                    f"Automatic fast-forward pull of wiki checkout {wiki_entry.repo_path} "
                    f"({wiki_entry.default_branch}) was blocked ({wk_reason}): {wk_detail}. "
                    "Resolve the conflict or divergence, then run `factory-ctl wiki sync`."
                )
            else:
                title = f"wiki primary checkout {wiki_entry.summary_label()}"
                body = (
                    f"Wiki checkout {wiki_entry.repo_path} ({wiki_entry.default_branch}) is "
                    f"{wiki_entry.summary_label()} vs {wiki_entry.remote}/{wiki_entry.default_branch}. "
                    "Auto-pull is disabled; run `factory-ctl wiki sync` to fast-forward."
                )
                if wiki_entry.fetch_error:
                    body = f"{body} (fetch_error={wiki_entry.fetch_error})"
            _, created = self.ledger.open_alert(
                title,
                body=body,
                source="git_freshness",
                repo="wiki",
                repo_path=wiki_entry.repo_path,
                dedupe_key="hq:git_freshness:wiki",
            )
            if created:
                alerts_opened += 1
        elif wiki_entry is not None or repos is None:
            alerts_resolved += self.ledger.resolve_alerts(
                dedupe_key="hq:git_freshness:wiki",
                source="git_freshness",
                resolved_by="git_freshness_auto_pulled" if _was_pulled(wiki_entry) else "git_freshness_clean",
            )

        other_breaking: list[tuple[RepoFreshness, str, str]] = []
        other_pulled = False
        other_entries_checked = False
        for entry in final_entries:
            if entry is dotfiles_entry or entry is wiki_entry:
                continue
            other_entries_checked = True
            if _was_pulled(entry):
                other_pulled = True
            needs, reason, detail = _needs_manual_alert(entry)
            if needs:
                other_breaking.append((entry, reason, detail))
        other_breaking.sort(
            key=lambda row: (0 if row[0].is_behind else 1, -(row[0].behind_count or 0), row[0].repo_name),
        )
        if other_breaking:
            if eff_auto_pull:
                listing = "; ".join(
                    f"{e.repo_name} ({reason}: {detail})" if detail else f"{e.repo_name} ({reason})"
                    for e, reason, detail in other_breaking
                )
                title = f"{len(other_breaking)} local repo(s) auto-pull blocked"
                body = (
                    f"Automatic fast-forward pull blocked on: {listing}. "
                    "Non-breaking repos pull automatically; resolve these conflicts or divergences manually."
                )
            else:
                listing = ", ".join(f"{e.repo_name} ({e.summary_label()})" for e, _, _ in other_breaking)
                title = f"{len(other_breaking)} local repo(s) stale/offline vs origin"
                body = (
                    f"Local primary checkouts behind/offline vs origin: {listing}. "
                    "Auto-pull is disabled; Factory spawns branch from origin/<default> when reachable."
                )
            open_alert_kwargs: dict[str, Any] = {
                "body": body,
                "source": "git_freshness",
                "dedupe_key": "hq:git_freshness:repos",
            }
            if len(other_breaking) == 1:
                open_alert_kwargs["repo"] = other_breaking[0][0].repo_name
                open_alert_kwargs["repo_path"] = other_breaking[0][0].repo_path
            _, created = self.ledger.open_alert(
                title,
                **open_alert_kwargs,
            )
            if created:
                alerts_opened += 1
        elif other_entries_checked or repos is None:
            alerts_resolved += self.ledger.resolve_alerts(
                dedupe_key="hq:git_freshness:repos",
                source="git_freshness",
                resolved_by="git_freshness_auto_pulled" if other_pulled else "git_freshness_clean",
            )

        return {
            **summary,
            "auto_pull_enabled": eff_auto_pull,
            "auto_heal_mode": eff_auto_heal,
            "pull_results": [r.to_dict() for r in pull_results],
            "healed_count": len(healed_results),
            "healed_results": [r.to_dict() for r in healed_results],
            "alerts_opened": alerts_opened,
            "alerts_resolved": alerts_resolved,
        }

    def heal_repos(
        self,
        *,
        repos: Sequence[str | Path | tuple[str, Path]] | None = None,
        wiki_dir: str | Path | None = None,
        home: Path | None = None,
        stash_conflicts: bool = False,
        backup_diverged: bool = False,
        dry_run: bool = False,
        fetch: bool = True,
        dotfiles_sync_fn: Callable[[Path], Mapping[str, Any]] | None = None,
        refresh_alerts: bool = True,
    ) -> dict[str, Any]:
        raw_entries = probe_local_repo_freshness(
            repos=repos,
            wiki_dir=wiki_dir,
            home=home,
            fetch=fetch,
            fetch_timeout=DEFAULT_GIT_FETCH_TIMEOUT_S,
        )

        try:
            real_dotfiles_path = (Path.home() / "dotfiles").resolve()
        except OSError:
            real_dotfiles_path = Path.home() / "dotfiles"

        def _is_dotfiles(entry: RepoFreshness) -> bool:
            return entry.repo_name == "dotfiles" or Path(entry.repo_path).name == "dotfiles"

        def _is_wiki(entry: RepoFreshness) -> bool:
            return entry.repo_name == "wiki" or Path(entry.repo_path).name == "linroot-wiki-code"

        def _make_heal_dotfiles_sync(before_sha: str) -> Callable[[Path], Mapping[str, Any]]:
            def _sync(repo_dir: Path) -> Mapping[str, Any]:
                from .fleet import sync_local_dotfiles

                units_changed = False
                if before_sha:
                    try:
                        proc = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(repo_dir),
                                "diff",
                                "--name-only",
                                f"{before_sha}..HEAD",
                                "--",
                                "factory/.config/systemd/user/",
                            ],
                            capture_output=True,
                            text=True,
                            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
                            timeout=5.0,
                            check=False,
                        )
                        units_changed = proc.returncode == 0 and bool((proc.stdout or "").strip())
                    except (OSError, subprocess.SubprocessError):
                        units_changed = False
                return sync_local_dotfiles(repo_dir=repo_dir, pull=False, ensure_services=units_changed)

            return _sync

        results: list[RepoHealResult] = []
        for entry in raw_entries:
            is_df = _is_dotfiles(entry)
            is_wk = _is_wiki(entry)
            post_fn: Callable[[Path], Mapping[str, Any]] | None = None
            if is_df and not dry_run:
                if dotfiles_sync_fn is not None:
                    post_fn = dotfiles_sync_fn
                else:
                    try:
                        entry_resolved = Path(entry.repo_path).resolve()
                    except OSError:
                        entry_resolved = Path(entry.repo_path)
                    if entry_resolved == real_dotfiles_path:
                        post_fn = _make_heal_dotfiles_sync(entry.local_default_sha or entry.head_sha)

            wiki_lock_acquired = False
            wiki_writer_lock_acquired = False
            if is_wk and not dry_run:
                try:
                    wiki_lock_acquired, _holder = self.ledger.acquire_lock("wiki", holder="git_freshness_heal")
                    if wiki_lock_acquired:
                        wiki_writer_lock_acquired, _wholder = self.ledger.acquire_lock(
                            "wiki_writer", holder="git_freshness_heal"
                        )
                        if not wiki_writer_lock_acquired:
                            try:
                                self.ledger.release_lock("wiki", holder="git_freshness_heal")
                            except Exception:
                                pass
                            wiki_lock_acquired = False
                except Exception:
                    if wiki_lock_acquired:
                        try:
                            self.ledger.release_lock("wiki", holder="git_freshness_heal")
                        except Exception:
                            pass
                    wiki_lock_acquired = False
                    wiki_writer_lock_acquired = False
                if not wiki_lock_acquired:
                    sha = entry.local_default_sha or entry.head_sha
                    results.append(
                        RepoHealResult(
                            repo_name=entry.repo_name,
                            repo_path=entry.repo_path,
                            default_branch=entry.default_branch,
                            current_branch=entry.current_branch,
                            action="skipped",
                            reason="wiki_locked",
                            detail="wiki lock is currently held",
                            dry_run=dry_run,
                            before_sha=sha,
                            after_sha=sha,
                            actions_taken=(),
                            chmod_dirs=(),
                            non_owner_dirs=(),
                            removed_rebase_head=False,
                            stash_ref="",
                            backup_branch="",
                            backup_sha="",
                            freshness=entry,
                        )
                    )
                    continue
            try:
                res = heal_repo(
                    entry,
                    stash_conflicts=stash_conflicts,
                    backup_diverged=backup_diverged,
                    dry_run=dry_run,
                    post_pull_fn=post_fn,
                )
            finally:
                if wiki_writer_lock_acquired:
                    try:
                        self.ledger.release_lock("wiki_writer", holder="git_freshness_heal")
                    except Exception:
                        pass
                if wiki_lock_acquired:
                    try:
                        self.ledger.release_lock("wiki", holder="git_freshness_heal")
                    except Exception:
                        pass
            results.append(res)

        report = summarize_repo_heal(results, dry_run=dry_run)
        if not dry_run:
            mutated = [r for r in results if r.action in ("healed", "pulled")]
            if mutated:
                try:
                    self.ledger.record_event(
                        "git_freshness_healed",
                        {
                            "count": len(mutated),
                            "repos": [
                                {
                                    "repo_name": r.repo_name,
                                    "repo_path": r.repo_path,
                                    "action": r.action,
                                    "reason": r.reason,
                                    "before_sha": r.before_sha,
                                    "after_sha": r.after_sha,
                                    "actions_taken": list(r.actions_taken),
                                    "stash_ref": r.stash_ref,
                                    "backup_branch": r.backup_branch,
                                }
                                for r in mutated
                            ],
                        },
                    )
                except Exception:
                    pass
            if refresh_alerts:
                target_repos = [(e.repo_name, Path(e.repo_path)) for e in raw_entries]
                alert_res = self.sync_git_freshness_alerts(
                    fetch=False,
                    repos=target_repos,
                    wiki_dir=wiki_dir,
                    dotfiles_sync_fn=dotfiles_sync_fn,
                )
                report["alerts_opened"] = int(alert_res.get("alerts_opened") or 0)
                report["alerts_resolved"] = int(alert_res.get("alerts_resolved") or 0)
                report["alert_refresh"] = {
                    "breaking_count": int(alert_res.get("breaking_count") or 0),
                    "alerts_opened": report["alerts_opened"],
                    "alerts_resolved": report["alerts_resolved"],
                }
        return report

    def _resolve_git_freshness_interval_s(self) -> float:
        raw_interval = os.environ.get("FACTORY_GIT_FRESHNESS_INTERVAL_S", "").strip()
        if raw_interval:
            try:
                return float(raw_interval)
            except ValueError:
                pass
        if self.fleet_config.is_worker():
            raw_worker = os.environ.get("FACTORY_GIT_FRESHNESS_WORKER_INTERVAL_S", "").strip()
            if raw_worker:
                try:
                    return float(raw_worker)
                except ValueError:
                    pass
            return DEFAULT_GIT_FRESHNESS_WORKER_INTERVAL_S
        return DEFAULT_GIT_FRESHNESS_INTERVAL_S

    def _git_freshness_startup_offset_s(self, interval_s: float) -> float:
        if interval_s <= 0.0:
            return 0.0
        raw_offset = os.environ.get("FACTORY_GIT_FRESHNESS_OFFSET_S", "").strip()
        if raw_offset:
            try:
                return max(0.0, float(raw_offset))
            except ValueError:
                pass
        if self.fleet_config.is_master():
            return min(DEFAULT_GIT_FRESHNESS_MASTER_OFFSET_S, interval_s / 2.0)
        if self.fleet_config.is_worker():
            host_name = self.fleet_config.resolved_host_name() or ""
            bucket = zlib.crc32(host_name.encode("utf-8", errors="replace")) % 600
            offset = 300.0 + float(bucket)
            return min(offset, max(0.0, interval_s - 1.0))
        return 0.0

    def _resolve_git_freshness_beads_offset_s(self) -> float:
        raw_offset = os.environ.get("FACTORY_GIT_FRESHNESS_BEADS_OFFSET_S", "").strip()
        if not raw_offset:
            return DEFAULT_GIT_FRESHNESS_BEADS_OFFSET_S
        try:
            return float(raw_offset)
        except ValueError:
            return DEFAULT_GIT_FRESHNESS_BEADS_OFFSET_S

    def _proactive_beads_sync_recent_or_active(self, beads_offset_s: float) -> bool:
        if self._proactive_beads_sync_lock.locked():
            return True
        if beads_offset_s <= 0.0:
            return False
        persisted_last_ts = 0.0
        state_path = self.ledger.db_path.parent / "proactive-beads-sync.json"
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    persisted_last_ts = float(loaded.get("last_sync_at") or 0.0)
            except (OSError, TypeError, ValueError):
                persisted_last_ts = 0.0
        last_ts = max(self._proactive_last_beads_sync, persisted_last_ts)
        return last_ts > 0.0 and (time.time() - last_ts) < beads_offset_s

    def _maybe_kick_git_freshness_async(self) -> bool:
        interval_s = self._resolve_git_freshness_interval_s()
        if interval_s <= 0.0:
            return False
        if self._git_freshness_thread is not None and self._git_freshness_thread.is_alive():
            return False
        mono_now = time.monotonic()
        if self._git_freshness_last_check == 0.0:
            offset_s = self._git_freshness_startup_offset_s(interval_s)
            if offset_s > 0.0 and (mono_now - self._git_freshness_init_monotonic) < offset_s:
                return False
        elif (mono_now - self._git_freshness_last_check) < interval_s:
            return False
        if self.fleet_config.is_master():
            beads_offset_s = self._resolve_git_freshness_beads_offset_s()
            if self._proactive_beads_sync_recent_or_active(beads_offset_s):
                return False
        self._git_freshness_last_check = mono_now

        def _runner() -> None:
            try:
                self.sync_git_freshness_alerts(fetch=True)
            except Exception as exc:
                self._record_async_watcher_error("git_freshness", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-git-freshness", daemon=True)
        self._git_freshness_thread = t
        t.start()
        return True

    def _maybe_kick_kube_watch_async(self) -> bool:
        cfg = self._explicit_kube_watch_config or load_kube_watch_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._kube_watch_thread is not None and self._kube_watch_thread.is_alive():
            return False
        is_due_fn = getattr(self.kube_watcher, "is_poll_due", None)
        if callable(is_due_fn) and not is_due_fn(cfg):
            return False

        def _runner() -> None:
            try:
                res = self.tick_kube_watch()
                if isinstance(res, Mapping) and (res.get("ok") is False or res.get("errors")):
                    errors_list = list(res.get("errors") or [])
                    err = str(res.get("error") or "; ".join(str(e) for e in errors_list[:3]))
                    self._record_async_watcher_error(
                        "kube_watch",
                        err or "tick_failed",
                        extra={"errors_count": len(errors_list)},
                    )
            except Exception as exc:
                self._record_async_watcher_error("kube_watch", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-kube-watch", daemon=True)
        self._kube_watch_thread = t
        t.start()
        return True

    def _maybe_kick_proactive_async(self) -> bool:
        cfg = self._explicit_proactive_config or load_proactive_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._proactive_thread is not None and self._proactive_thread.is_alive():
            return False
        mono_now = time.monotonic()
        if self._proactive_last_tick > 0.0 and (mono_now - self._proactive_last_tick) < cfg.poll_interval_s:
            return False

        def _runner() -> None:
            try:
                res = self.tick_proactive()
                if isinstance(res, Mapping) and res.get("ok") is False:
                    self._record_async_watcher_error("proactive", str(res.get("error") or "tick_failed"))
            except Exception as exc:
                self._record_async_watcher_error("proactive", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-proactive-watch", daemon=True)
        self._proactive_thread = t
        t.start()
        return True

    def _spawn_remote_for_dispatcher(
        self,
        *,
        machine: str,
        repo_path: str,
        repo: str = "",
        issue_id: str,
        title: str = "",
        body: str = "",
        labels: Sequence[str] = (),
    ) -> dict[str, Any]:
        rem_machine, raw_path = split_machine_key(repo_path)
        target_machine = (machine or rem_machine or "").strip()
        eff_path = raw_path or repo_path
        if not target_machine:
            raise RuntimeError(f"remote_spawn_missing_machine:{repo}:{issue_id}")
        if not eff_path:
            raise RuntimeError(f"remote_spawn_missing_repo_path:{target_machine}:{repo}:{issue_id}")
        argv = ["spawn", "--repo", eff_path, issue_id, "--no-focus"]
        if title:
            argv.extend(["--title", title])
        if body:
            argv.extend(["--body", body])
        return run_remote_factory_json(
            target_machine,
            argv,
            hc_binary=self.herdr.hc_binary,
            timeout_s=150.0,
        )

    def tick_dispatcher(
        self,
        *,
        force: bool = False,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        cfg = self._explicit_dispatcher_config or load_dispatcher_config()
        self.dispatcher_config = cfg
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
        mono_now = time.monotonic()
        if not force and self._dispatcher_last_tick > 0.0 and (mono_now - self._dispatcher_last_tick) < cfg.poll_interval_s:
            return {
                "ok": True,
                "skipped": True,
                "reason": "cooldown",
                "spawned": [],
                "advanced": [],
                "completed": [],
                "paused": [],
                "dead_lettered": [],
                "recovered": [],
            }
        self._dispatcher_last_tick = mono_now
        return self.auto_dispatcher.tick(force=force, dry_run=dry_run)

    def _maybe_kick_dispatcher_async(self) -> bool:
        cfg = self._explicit_dispatcher_config or load_dispatcher_config()
        if not cfg.enabled or cfg.paused:
            return False
        if self._dispatcher_thread is not None and self._dispatcher_thread.is_alive():
            return False
        mono_now = time.monotonic()
        if self._dispatcher_last_tick > 0.0 and (mono_now - self._dispatcher_last_tick) < cfg.poll_interval_s:
            return False

        def _runner() -> None:
            try:
                res = self.tick_dispatcher()
                if isinstance(res, Mapping) and res.get("ok") is False:
                    self._record_async_watcher_error("dispatcher", str(res.get("error") or "tick_failed"))
            except Exception as exc:
                self._record_async_watcher_error("dispatcher", f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=_runner, name="factory-auto-dispatcher", daemon=True)
        self._dispatcher_thread = t
        t.start()
        return True

    def tick_thinker_watch(
        self,
        *,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run one bounded Thinker M2M poll, organize, analyze, and bead-execution tick."""
        cfg = self._explicit_thinker_watch_config or load_thinker_watch_config()
        self.thinker_watch_config = cfg
        return self.thinker_watcher.tick(
            cfg_override=cfg,
            force=force,
            dry_run=dry_run or self.dry_run,
        )

    def tick_niche_researcher(
        self,
        *,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run one bounded Niche Finder Super Crawler / Neon XHigh poll or 06:00 MSK tick."""
        cfg = self._explicit_niche_researcher_config or load_niche_researcher_config()
        self.niche_researcher_config = cfg
        return self.niche_researcher.tick(
            force=force,
            dry_run=dry_run or self.dry_run,
        )

    def tick_kube_watch(
        self,
        *,
        force: bool = False,
        dry_run: bool = False,
        sources: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Run one bounded Kubernetes alert / CVE / Renovate PR watch tick."""
        cfg = self._explicit_kube_watch_config or load_kube_watch_config()
        self.kube_watch_config = cfg
        res = self.kube_watcher.tick(
            cfg_override=cfg,
            force=force,
            dry_run=dry_run or self.dry_run,
            sources=sources,
        )
        if res.get("alerts_resolved") and not self.dry_run and not dry_run:
            try:
                self._publish_sidebar_stats()
            except Exception:
                pass
        return res

    def _herdr_ready_for_worktree(self, *, attach_if_reachable: bool = False) -> bool:
        if self.herdr.is_inside_herdr():
            return True
        if attach_if_reachable and self.herdr.backend_name == "app":
            return _probe_hc(self.herdr.hc_binary)
        return False

    def _probe_host_capabilities(self, cfg: ProactiveConfig | None = None) -> HostCapabilities:
        active_cfg = cfg or self.proactive_config
        return probe_host_capabilities(
            host_name=self.fleet_config.resolved_host_name(),
            hc_binary=self.herdr.hc_binary,
            min_free_ram_gb=active_cfg.min_free_ram_gb,
            min_free_disk_gb=active_cfg.min_free_disk_gb,
        )

    def _check_master_candidate_capability(
        self,
        cand: Any,
        host_caps: HostCapabilities,
    ) -> RepoCapability:
        repo_cap = check_repo_capability(cand.repo_path, host_caps)
        if not repo_cap.capable:
            return repo_cap
        if has_remote_factory_branch(cand.repo_path, cand.issue_id):
            return RepoCapability(
                repo_name=repo_cap.repo_name,
                repo_path=repo_cap.repo_path,
                capable=False,
                reasons=(*repo_cap.reasons, "remote_factory_branch_exists"),
                delivery_style=repo_cap.delivery_style,
                has_ci=repo_cap.has_ci,
                has_beads=repo_cap.has_beads,
                remote_url=repo_cap.remote_url,
                remote_host=repo_cap.remote_host,
                missing_tools=repo_cap.missing_tools,
            )
        return repo_cap

    def _refresh_fleet_config(self) -> FleetConfig:
        if self._explicit_fleet_config is not None:
            return self._explicit_fleet_config
        cfg = load_fleet_config()
        self.fleet_config = cfg
        if self._explicit_max_lanes is None:
            self.max_lanes = resolve_max_lanes(None, fleet_config=cfg)
        if self._explicit_max_held_lanes is None:
            self.max_held_lanes = resolve_max_held_lanes(None, fleet_config=cfg, max_lanes=self.max_lanes)
        return cfg

    def _persist_master_fleet_discovery(self, snapshots: Sequence[RemoteHostSnapshot] = ()) -> bool:
        if self.dry_run or self._explicit_fleet_config is not None or not self.fleet_config.is_master():
            return False
        worker_machines = [s.machine for s in snapshots if s.ok and s.role == "worker"]
        updated_cfg, saved = sync_master_fleet_config(self.fleet_config, worker_machines=worker_machines)
        self.fleet_config = updated_cfg
        if saved:
            self.ledger.record_event(
                "fleet_config_reconciled",
                {"machines": list(updated_cfg.machines), "auto_discover_hc": updated_cfg.auto_discover_hc},
            )
        return saved

    def _reconcile_master_fleet_on_up(self) -> bool:
        if self.dry_run or getattr(self.herdr, "dry_run", False) or self._explicit_fleet_config is not None or not self.fleet_config.is_master():
            return False
        repaired = self._persist_master_fleet_discovery()
        persisted = False
        try:
            poll_cfg = replace(self.fleet_config, poll_timeout_s=min(float(self.fleet_config.poll_timeout_s), 10.0))
            snapshots = collect_fleet_snapshots(
                poll_cfg,
                include_beads=False,
                include_skills=False,
                hc_binary=self.herdr.hc_binary,
            )
            persisted = self._persist_master_fleet_discovery(snapshots)
        except Exception:
            persisted = False
        return bool(repaired or persisted)

    def flash_bump(
        self,
        repo_path: str | Path,
        issue_id: str,
        *,
        title: str = "",
        description: str = "",
        allow_blocking_ci: bool = True,
    ) -> dict[str, Any]:
        """Attempt a DeepSeek Flash fast-path for a Renovate PR or bounded pin-bump Bead."""
        res = try_flash_version_bump_fast_path(
            repo_path,
            issue_id,
            ledger=self.ledger,
            flash_router=self._get_flash_router(),
            title=title,
            description=description,
            allow_blocking_ci=allow_blocking_ci,
            track_release_fn=self.releases.track_release,
        )
        return res.to_dict()

    def _flash_bump_remote(
        self,
        machine: str,
        repo_path: str,
        issue_id: str,
        *,
        allow_blocking_ci: bool = False,
        timeout_s: float = 150.0,
    ) -> dict[str, Any] | None:
        """Relay `factory-ctl flash-bump` to a remote worker and accept exit 0/2 JSON payloads."""
        argv = ["flash-bump", "--repo", repo_path, issue_id]
        if allow_blocking_ci:
            argv.append("--allow-blocking-ci")
        proc = run_remote_factory_ctl(
            machine,
            argv,
            hc_binary=self.herdr.hc_binary,
            timeout_s=timeout_s,
            capture_output=True,
        )
        if proc.returncode not in (0, 2):
            return None
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _maybe_sync_fleet_beads_for_proactive(
        self,
        cfg: ProactiveConfig,
        *,
        local_repos: Sequence[Path],
        dry_run: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        if cfg.beads_sync_interval_s <= 0:
            return {"attempted": False, "skipped": True, "reason": "disabled"}
        if dry_run or self.dry_run:
            return {"attempted": False, "skipped": True, "reason": "dry_run"}
        if not self.fleet_config.is_master():
            return {"attempted": False, "skipped": True, "reason": "not_master"}
        if self._git_freshness_thread is not None and self._git_freshness_thread.is_alive():
            return {"attempted": False, "skipped": True, "reason": "git_freshness_active"}
        if not self._proactive_beads_sync_lock.acquire(blocking=False):
            return {"attempted": False, "skipped": True, "reason": "busy"}

        fd: int | None = None
        locked_file = False
        try:
            state_dir = self.ledger.db_path.parent
            state_dir.mkdir(parents=True, exist_ok=True)
            lock_path = state_dir / "proactive-beads-sync.lock"
            state_path = state_dir / "proactive-beads-sync.json"
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked_file = True
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    return {"attempted": False, "skipped": True, "reason": "busy"}
                return {"attempted": False, "skipped": True, "reason": f"lock_error:{exc}"}

            ref_now = time.time() if now is None else float(now)
            persisted_last_ts = 0.0
            if state_path.is_file():
                try:
                    loaded = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        persisted_last_ts = float(loaded.get("last_sync_at") or 0.0)
                except (OSError, TypeError, ValueError):
                    persisted_last_ts = 0.0
            last_ts = max(self._proactive_last_beads_sync, persisted_last_ts)
            if last_ts > 0.0 and (ref_now - last_ts) < cfg.beads_sync_interval_s:
                return {
                    "attempted": False,
                    "skipped": True,
                    "reason": "throttled",
                    "next_sync_in_s": round(cfg.beads_sync_interval_s - (ref_now - last_ts), 1),
                }

            timeout_s = min(max(float(self.fleet_config.poll_timeout_s) * 2.0, 20.0), 45.0)
            ok = False
            synced_repos = 0
            skipped_no_remote = 0
            skipped_no_remote_dolt_ref = 0
            failed_repos = 0
            offline_machines: list[str] = []
            error = ""
            try:
                raw = sync_fleet_beads(
                    self.fleet_config,
                    local_repos=local_repos,
                    hc_binary=self.herdr.hc_binary,
                    timeout_s=timeout_s,
                    remote_timeout_s=max(timeout_s, 180.0),
                )
                summary = raw.get("summary") if isinstance(raw, Mapping) and isinstance(raw.get("summary"), Mapping) else {}
                ok = bool(summary.get("ok", raw.get("ok", False) if isinstance(raw, Mapping) else False))
                synced_repos = int(summary.get("synced_repos", 0) or 0)
                skipped_no_remote = int(summary.get("skipped_no_remote", 0) or 0)
                skipped_no_remote_dolt_ref = int(summary.get("skipped_no_remote_dolt_ref", 0) or 0)
                failed_repos = int(summary.get("failed_repos", 0) or 0)
                offline_machines = list(raw.get("offline_machines") or []) if isinstance(raw, Mapping) else []
                error = str(raw.get("error") or "") if isinstance(raw, Mapping) else ""
            except Exception as exc:
                ok = False
                error = str(exc)

            self._proactive_last_beads_sync = ref_now
            tmp_path = state_path.with_suffix(".json.tmp")
            try:
                tmp_path.write_text(
                    json.dumps({"last_sync_at": ref_now, "ok": ok, "error": error}, indent=2) + "\n",
                    encoding="utf-8",
                )
                os.replace(tmp_path, state_path)
            except OSError:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass

            result = {
                "attempted": True,
                "skipped": False,
                "ok": ok,
                "synced_repos": synced_repos,
                "skipped_no_remote": skipped_no_remote,
                "skipped_no_remote_dolt_ref": skipped_no_remote_dolt_ref,
                "failed_repos": failed_repos,
                "offline_machines": offline_machines,
                "error": error,
            }
            self.ledger.record_event("proactive_beads_sync", {"trigger": "periodic", **result})
            return result
        finally:
            if fd is not None:
                if locked_file:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._proactive_beads_sync_lock.release()

    def _sync_single_repo_beads_for_missing_issue(
        self,
        repo_root: Path,
        repo_name: str,
        *,
        issue_id: str,
    ) -> dict[str, Any]:
        canon_repo = canonical_repo_name(repo_name, str(repo_root))
        if self.dry_run:
            return {"attempted": False, "skipped": True, "reason": "dry_run", "repo": canon_repo}

        if self.fleet_config.is_master():
            try:
                raw = sync_fleet_beads(
                    self.fleet_config,
                    local_repos=[repo_root],
                    repo_filter=[canon_repo],
                    hc_binary=self.herdr.hc_binary,
                    timeout_s=30.0,
                )
                summary = dict(raw.get("summary") or {}) if isinstance(raw, Mapping) else {}
                return {
                    "attempted": True,
                    "mode": "master",
                    "repo": canon_repo,
                    "issue_id": issue_id,
                    "ok": bool(summary.get("ok", raw.get("ok", True) if isinstance(raw, Mapping) else False)),
                    "summary": summary,
                    "offline_machines": list(raw.get("offline_machines") or []) if isinstance(raw, Mapping) else [],
                }
            except Exception as exc:
                return {
                    "attempted": True,
                    "mode": "master",
                    "repo": canon_repo,
                    "issue_id": issue_id,
                    "ok": False,
                    "error": str(exc),
                }

        if self.fleet_config.is_worker():
            master_error = ""
            if self.fleet_config.master:
                try:
                    remote_res = run_remote_factory_json(
                        self.fleet_config.master,
                        [
                            "fleet",
                            "sync-beads",
                            "--repo",
                            canon_repo,
                            "--machine",
                            self.fleet_config.resolved_host_name(),
                            "--json",
                        ],
                        hc_binary=self.herdr.hc_binary,
                        timeout_s=30.0,
                    )
                    summary = dict(remote_res.get("summary") or {}) if isinstance(remote_res, Mapping) else {}
                    remote_ok = bool(summary.get("ok", remote_res.get("ok", True) if isinstance(remote_res, Mapping) else False))
                    if remote_ok:
                        return {
                            "attempted": True,
                            "mode": "worker_master_sync",
                            "repo": canon_repo,
                            "issue_id": issue_id,
                            "master": self.fleet_config.master,
                            "ok": True,
                            "summary": summary,
                            "offline_machines": list(remote_res.get("offline_machines") or []) if isinstance(remote_res, Mapping) else [],
                        }
                    master_error = str(remote_res.get("error") or "master sync reported not ok") if isinstance(remote_res, Mapping) else "master sync reported not ok"
                except Exception as exc:
                    master_error = str(exc)

            mode = "worker_local_fallback" if self.fleet_config.master else "worker_local_only"
            try:
                raw = sync_fleet_beads(
                    self.fleet_config,
                    local_repos=[repo_root],
                    local_only=True,
                    repo_filter=[canon_repo],
                    hc_binary=self.herdr.hc_binary,
                    timeout_s=30.0,
                )
                summary = dict(raw.get("summary") or {}) if isinstance(raw, Mapping) else {}
                out: dict[str, Any] = {
                    "attempted": True,
                    "mode": mode,
                    "repo": canon_repo,
                    "issue_id": issue_id,
                    "ok": bool(summary.get("ok", raw.get("ok", True) if isinstance(raw, Mapping) else False)),
                    "summary": summary,
                }
                if master_error:
                    out["master_error"] = master_error
                return out
            except Exception as exc:
                out = {
                    "attempted": True,
                    "mode": mode,
                    "repo": canon_repo,
                    "issue_id": issue_id,
                    "ok": False,
                    "error": str(exc),
                }
                if master_error:
                    out["master_error"] = master_error
                return out

        try:
            raw = sync_fleet_beads(
                self.fleet_config,
                local_repos=[repo_root],
                local_only=True,
                repo_filter=[canon_repo],
                hc_binary=self.herdr.hc_binary,
                timeout_s=30.0,
            )
            summary = dict(raw.get("summary") or {}) if isinstance(raw, Mapping) else {}
            return {
                "attempted": True,
                "mode": "standalone_local_only",
                "repo": canon_repo,
                "issue_id": issue_id,
                "ok": bool(summary.get("ok", raw.get("ok", True) if isinstance(raw, Mapping) else False)),
                "summary": summary,
            }
        except Exception as exc:
            return {
                "attempted": True,
                "mode": "standalone_local_only",
                "repo": canon_repo,
                "issue_id": issue_id,
                "ok": False,
                "error": str(exc),
            }

    def tick_proactive(self, *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
        """Run one bounded proactive evaluation + execution tick (works standalone or Master HQ)."""
        self._refresh_fleet_config()
        cfg = self._explicit_proactive_config or load_proactive_config()
        self.proactive_config = cfg
        mono_now = time.monotonic()
        if not force and self._proactive_last_tick > 0.0 and (mono_now - self._proactive_last_tick) < cfg.poll_interval_s:
            return {"skipped": True, "reason": "cooldown", "spawned": [], "proposed": []}
        self._proactive_last_tick = mono_now

        if not cfg.enabled:
            return {"skipped": True, "reason": "disabled", "spawned": [], "proposed": []}
        if cfg.paused:
            return {"skipped": True, "reason": "paused", "spawned": [], "proposed": []}

        local_lanes = self.ledger.list_lanes(active_only=False)
        local_releases = self.ledger.list_releases(active_only=False)
        extra_repos = [ln.repo_root for ln in local_lanes if ln.repo_root]
        local_repos = discover_local_bead_repos(extra_repos=extra_repos)
        beads_sync_meta = self._maybe_sync_fleet_beads_for_proactive(
            cfg,
            local_repos=local_repos,
            dry_run=dry_run,
        )
        local_beads = collect_local_beads(local_repos)

        remote_snaps: list[RemoteHostSnapshot] = []
        if self.fleet_config.is_master():
            try:
                remote_snaps = collect_fleet_snapshots(
                    self.fleet_config,
                    include_beads=True,
                    include_skills=False,
                    include_tokens=False,
                    hc_binary=self.herdr.hc_binary,
                )
            except Exception:
                remote_snaps = []
            if not dry_run:
                self._persist_master_fleet_discovery(remote_snaps)

        online_workers = tuple(
            snap.machine for snap in remote_snaps if snap.ok and snap.role == "worker"
        )
        all_lanes = list(local_lanes)
        all_releases = list(local_releases)
        for snap in remote_snaps:
            if snap.ok:
                all_lanes.extend(snap.lanes)
                all_releases.extend(snap.releases)

        prefer_remote = (
            self.fleet_config.is_master()
            and bool(online_workers)
            and cfg.master_spawn_policy != "always"
        )
        candidates = gather_proactive_candidates(
            local_beads,
            remote_snaps,
            auto_spawn_label=cfg.auto_spawn_label,
            preferred_worker=cfg.preferred_worker,
            prefer_remote=prefer_remote,
        )
        local_issue_paths, worker_issue_paths = gather_proactive_host_issue_paths(
            local_beads,
            remote_snaps,
        )
        recent_events = self.ledger.list_events(since=time.time() - cfg.cooldown_seconds)
        triage_records = self.ledger.list_proactive_triage()
        def _renudge_proactive(due_proposals: Sequence[Any]) -> bool:
            if dry_run or self.dry_run:
                return True
            payload = {
                "event": "PROACTIVE_RENUDGE",
                "pending_proposals": [
                    {
                        "dedupe_key": p.dedupe_key,
                        "issue_id": p.issue_id,
                        "repo": p.repo,
                        "repo_path": p.repo_path,
                        "machine": p.machine,
                        "priority": p.priority,
                        "title": p.title,
                    }
                    for p in due_proposals
                ],
                "instruction": "Verify each pending proposal via read-only subagent, close duplicates/stale beads, record proactive triage verdicts, and emit structured proactive_notify cards only for verified human blockers.",
            }
            res = self._dispatch_or_queue_proactive_message(
                f"PROACTIVE_DIGEST {json.dumps(payload, ensure_ascii=False, sort_keys=True)}",
                key="proactive_renudge",
                priority=1,
                fallback_to_ceo=False,
            )
            return bool(res.get("delivered") or res.get("queued"))

        reconcile_res = reconcile_proactive_proposals(
            ledger=self.ledger,
            lanes=all_lanes,
            releases=all_releases,
            triage_records=triage_records,
            escalation_timeout_s=cfg.proposal_escalation_seconds,
            renudge_fn=_renudge_proactive,
            dry_run=dry_run or self.dry_run,
        )
        alerts_resolved = reconcile_stale_alerts(
            ledger=self.ledger,
            lanes=all_lanes,
            triage_records=triage_records,
            local_beads_snapshot=local_beads,
            remote_snapshots=remote_snaps,
            dry_run=dry_run or self.dry_run,
        )
        if reconcile_res.get("escalated") or reconcile_res.get("resolved") or alerts_resolved:
            try:
                self._publish_sidebar_stats()
            except Exception:
                pass
        pending_proposals = self.ledger.list_proactive_proposals(status="pending")
        open_alerts = self.ledger.list_alerts(open_only=True)
        closed_issues = merge_proactive_closed_issues(local_beads, remote_snaps)

        host_caps: HostCapabilities | None = None
        repo_cap_fn: Callable[[Any], RepoCapability] | None = None
        if self.fleet_config.is_master() and (
            (not online_workers and cfg.master_spawn_policy in ("when_no_workers", "always"))
            or cfg.master_spawn_policy == "always"
        ):
            host_caps = self._probe_host_capabilities(cfg)
            cap_cache: dict[tuple[str, str], RepoCapability] = {}

            def _repo_cap(cand: Any) -> RepoCapability:
                ck = (str(cand.repo_path), str(cand.issue_id))
                cached = cap_cache.get(ck)
                if cached is None:
                    cached = self._check_master_candidate_capability(cand, host_caps)
                    cap_cache[ck] = cached
                return cached

            repo_cap_fn = _repo_cap

        worker_max_held: dict[str, int | None] = {}
        worker_resources: dict[str, dict[str, Any]] = {}
        for snap in remote_snaps:
            if not snap.ok or snap.role != "worker":
                continue
            if snap.max_held_lanes is not None:
                worker_max_held[snap.machine] = snap.max_held_lanes
            elif snap.max_lanes is not None and snap.max_lanes > 0:
                worker_max_held[snap.machine] = max(2, int(snap.max_lanes))
            if snap.host_resources:
                worker_resources[snap.machine] = dict(snap.host_resources)
        worker_repo_paths = gather_proactive_worker_repo_paths(remote_snaps)
        local_resources: HostResources | None = host_resources_from_capabilities(host_caps)
        if local_resources is None and self.fleet_config.is_master():
            try:
                local_resources = probe_host_resources()
            except Exception:
                local_resources = None

        active_dispatch_keys: set[str] = set()
        if hasattr(self.ledger, "list_dispatch_items"):
            try:
                owned_statuses = tuple(ACTIVE_DISPATCH_STATUSES | PAUSED_DISPATCH_STATUSES | {"dead_letter"})
                for dit in self.ledger.list_dispatch_items(statuses=owned_statuses, limit=1000):
                    active_dispatch_keys.add(dit.item_key)
                    if dit.issue_id:
                        active_dispatch_keys.add(dit.issue_id)
            except Exception:
                pass

        plan = evaluate_proactive_tick(
            cfg,
            candidates=candidates,
            lanes=all_lanes,
            releases=all_releases,
            recent_events=recent_events,
            triage_records=triage_records,
            pending_proposals=pending_proposals,
            fleet_role=self.fleet_config.role,
            online_workers=online_workers,
            host_capabilities=host_caps,
            repo_capability_fn=repo_cap_fn,
            local_issue_paths=local_issue_paths,
            worker_issue_paths=worker_issue_paths,
            local_max_held_lanes=self.max_held_lanes,
            worker_max_held_lanes=worker_max_held,
            worker_resources=worker_resources,
            local_resources=local_resources,
            worker_repo_paths=worker_repo_paths,
            open_alerts=open_alerts,
            closed_issues=closed_issues,
            active_dispatch_keys=active_dispatch_keys,
        )

        def _spawn_local(repo_path: str, issue_id: str) -> dict[str, Any]:
            lane = self.spawn(
                Path(repo_path),
                issue_id,
                focus=False,
                attach_herdr_if_reachable=True,
            )
            return lane.to_dict()

        def _notify_proactive(msg: str) -> dict[str, Any]:
            if self.dry_run:
                return {"delivered": True, "target": "proactive"}
            return self._dispatch_or_queue_proactive_message(
                msg,
                key="proactive_digest",
                priority=2,
                fallback_to_ceo=True,
            )

        def _subagent_tier(cand: Any) -> dict[str, Any]:
            facts = compute_candidate_tier_facts(cand, candidates)
            res = self.jev.gate10_subagent_tier(
                issue_id=cand.issue_id,
                title=cand.title,
                repo=cand.repo,
                priority=cand.priority,
                issue_type=cand.issue_type,
                labels=cand.labels,
                computed=facts,
            )
            return dict(res.decision)

        def _fast_path(cand: Any) -> dict[str, Any] | None:
            canon_repo = canonical_repo_name(cand.repo, cand.repo_path, cand.machine)
            remote_machine, raw_path = split_machine_key(cand.repo_path)
            target_machine = (cand.machine or remote_machine or "").strip()
            local_host = (self.fleet_config.host_name or "").strip()
            if target_machine and target_machine != local_host:
                remote_repo = (
                    worker_issue_paths.get(target_machine, {}).get((canon_repo, cand.issue_id))
                    or raw_path
                    or cand.repo_path
                )
                if not remote_repo:
                    return None
                return self._flash_bump_remote(
                    target_machine,
                    remote_repo,
                    cand.issue_id,
                    allow_blocking_ci=False,
                )
            local_repo = (
                raw_path or cand.repo_path
                if not target_machine
                else (local_issue_paths.get((canon_repo, cand.issue_id)) or raw_path or cand.repo_path)
            )
            if not local_repo or not Path(local_repo).expanduser().is_dir():
                return None
            return try_flash_version_bump_fast_path(
                local_repo,
                cand.issue_id,
                ledger=self.ledger,
                flash_router=self._get_flash_router(),
                title=cand.title,
                allow_blocking_ci=False,
                track_release_fn=self.releases.track_release,
            ).to_dict()

        def _sync_repo_beads(repo_name: str, target_machine: str) -> dict[str, Any]:
            try:
                is_master = self.fleet_config.is_master()
                return sync_fleet_beads(
                    self.fleet_config,
                    local_repos=local_repos,
                    local_only=not is_master,
                    repo_filter=[repo_name],
                    machine_filter=([target_machine] if (target_machine and is_master) else ()),
                    hc_binary=self.herdr.hc_binary,
                    timeout_s=30.0,
                )
            except Exception as exc:
                return {"summary": {"ok": False}, "ok": False, "error": str(exc)}

        exec_res = execute_proactive_plan(
            plan,
            ledger=self.ledger,
            spawn_local_fn=_spawn_local,
            sync_beads_fn=_sync_repo_beads,
            notify_agent_fn=_notify_proactive,
            subagent_tier_fn=_subagent_tier,
            fast_path_fn=_fast_path if (cfg.flash_fast_path and not dry_run and not self.dry_run) else None,
            dry_run=dry_run or self.dry_run,
            cfg=cfg,
            local_issue_paths=local_issue_paths,
            all_candidates=candidates,
            active_lanes=all_lanes,
            triage_records=triage_records,
            open_alerts=open_alerts,
            closed_issues=closed_issues,
            persistent_queue=self._in_process_all,
        )
        exec_res["beads_sync"] = beads_sync_meta
        if reconcile_res.get("escalated"):
            exec_res["escalated"] = reconcile_res["escalated"]
        if reconcile_res.get("resolved"):
            exec_res["reconciled_resolved"] = reconcile_res["resolved"]
        if alerts_resolved:
            exec_res["alerts_resolved"] = alerts_resolved
        return exec_res

    def up(
        self,
        hq_cwd: str | Path | None = None,
        *,
        worker: bool = False,
        with_proactive: bool = False,
        with_decisions: bool = False,
        with_deployments: bool = False,
        focus: bool = True,
        ensure_pane: bool = False,
        if_worker: bool = False,
        if_master: bool = False,
    ) -> dict[str, Any]:
        """Initialize singleton factory-hq workspace at top of list with CEO + live boards (or headless worker)."""
        self._refresh_fleet_config()
        if if_master and not self.fleet_config.is_master():
            return {
                "action": "skipped_not_master",
                "skipped": True,
                "reason": "not_master",
                "role": self.fleet_config.role,
            }
        if if_worker and not self.fleet_config.is_worker():
            return {
                "action": "skipped_not_worker",
                "role": self.fleet_config.role,
            }
        hq_dir = Path(hq_cwd or Path.home() / ".local/state/factory").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        if worker or self.fleet_config.is_worker():
            return self._up_worker(hq_dir, focus=focus, ensure_pane=ensure_pane)
        self._reconcile_master_fleet_on_up()
        cwd = str(hq_dir)

        existing_hq, existing_ceo_ws = self._find_existing_hq()
        if existing_hq:
            moved = self.herdr.workspace_move(existing_hq, insert_index=0)
            self.herdr.workspace_focus(existing_hq)
            try:
                panes = self.herdr.pane_list(existing_hq)
            except Exception:
                panes = []
            if not existing_ceo_ws:
                if panes and isinstance(panes[0], dict) and panes[0].get("pane_id"):
                    ceo_pane = str(panes[0]["pane_id"])
                    ceo_settings = self._write_ceo_settings(hq_dir)
                    resume_sid = self._resolve_singleton_resume_session("ceo", pane_id=ceo_pane)
                    ceo_blocked, replayed_lanes = self._launch_ceo_in_pane(
                        ceo_pane,
                        ceo_settings,
                        resume_session_id=resume_sid,
                    )
                    board_pane, beads_pane = self._ensure_beads_pane(existing_hq, panes, cwd, ceo_pane=ceo_pane)
                    if beads_pane:
                        panes = [*panes, {"pane_id": beads_pane, "terminal_title_stripped": self._hq_command("beads-watch")}]
                    stats_pane = self._ensure_stats_pane(existing_hq, panes, cwd, ceo_pane=ceo_pane)
                    payload: dict[str, Any] = {
                        "action": "recovered_ceo",
                        "workspace_id": existing_hq,
                        "ceo_pane": ceo_pane,
                        "ceo_settings": str(ceo_settings),
                        "ceo_blocked": ceo_blocked,
                        "pinned_top": moved,
                        "replayed_lanes": replayed_lanes,
                    }
                    if beads_pane:
                        payload["board_pane"] = board_pane
                        payload["beads_pane"] = beads_pane
                    if stats_pane:
                        payload["stats_pane"] = stats_pane
                    self.ledger.record_event("factory_up", payload)
                    return dict(payload)
            ceo_pane = None
            try:
                for agent in self.herdr.agent_list():
                    if isinstance(agent, dict) and agent.get("name") == "ceo" and agent.get("workspace_id") == existing_hq and agent.get("pane_id"):
                        ceo_pane = str(agent["pane_id"])
                        break
            except Exception:
                ceo_pane = None
            if not ceo_pane and panes and isinstance(panes[0], dict) and panes[0].get("pane_id"):
                ceo_pane = str(panes[0]["pane_id"])
            self._write_ceo_settings(hq_dir)
            board_pane, beads_pane = self._ensure_beads_pane(existing_hq, panes, cwd, ceo_pane=ceo_pane)
            if beads_pane:
                panes = [*panes, {"pane_id": beads_pane, "terminal_title_stripped": self._hq_command("beads-watch")}]
            stats_pane = self._ensure_stats_pane(existing_hq, panes, cwd, ceo_pane=ceo_pane)
            if beads_pane or stats_pane:
                action = "backfilled_beads" if beads_pane else "backfilled_stats"
                bf_payload: dict[str, Any] = {
                    "action": action,
                    "workspace_id": existing_hq,
                    "pinned_top": moved,
                }
                if beads_pane:
                    bf_payload["board_pane"] = board_pane
                    bf_payload["beads_pane"] = beads_pane
                if stats_pane:
                    bf_payload["ceo_pane"] = ceo_pane
                    bf_payload["stats_pane"] = stats_pane
                self.ledger.record_event("factory_up", bf_payload)
                return dict(bf_payload)
            restarted_watch = False
            if not self.dry_run and not getattr(self.herdr, "dry_run", False) and not is_watch_running(self.ledger.db_path):
                restarted_watch = self._revive_watch_in_workspace(
                    existing_hq,
                    exclude_panes={ceo_pane} if ceo_pane else set(),
                )
            existing_res: dict[str, Any] = {
                "action": "restarted_watch" if restarted_watch else "already_running",
                "workspace_id": existing_hq,
                "pinned_top": moved,
                "restarted_watch": restarted_watch,
            }
            if with_proactive or self._find_existing_proactive()[0] is not None:
                try:
                    existing_res["proactive"] = self.up_proactive(hq_dir)
                except Exception:
                    pass
            if with_decisions or self._find_existing_decisions() is not None:
                try:
                    existing_res["decisions"] = self.up_decisions(hq_dir, focus=False)
                except Exception:
                    pass
            if with_deployments or self._find_existing_deployments() is not None:
                try:
                    existing_res["deployments"] = self.up_deployments(hq_dir, focus=False)
                except Exception:
                    pass
            return existing_res
        if existing_ceo_ws:
            raise RuntimeError(
                f"Another CEO agent is already running in workspace {existing_ceo_ws}; close it before running factory-ctl up."
            )

        ceo_settings = self._write_ceo_settings(hq_dir)
        ws = self.herdr.workspace_create("factory-hq", cwd=cwd, focus=True)
        ws_id = _extract_workspace_id(ws)
        pinned_top = False
        if ws_id:
            pinned_top = self.herdr.workspace_move(ws_id, insert_index=0)
        ceo_pane = _extract_pane_id(ws)
        board_pane = None
        beads_pane = None
        stats_pane = None
        ceo_blocked = False
        replayed_lanes: list[str] = []
        if ceo_pane:
            split = self.herdr.pane_split(ceo_pane, direction="right", cwd=cwd, focus=False)
            board_pane = _extract_pane_id(split)
            if board_pane:
                self.herdr.pane_run(board_pane, self._hq_command("watch"))
                beads_split = self.herdr.pane_split(board_pane, direction="down", cwd=cwd, focus=False)
                beads_pane = _extract_pane_id(beads_split)
                if beads_pane:
                    self.herdr.pane_run(beads_pane, self._hq_command("beads-watch"))
            stats_split = self.herdr.pane_split(ceo_pane, direction="down", cwd=cwd, focus=False)
            stats_pane = _extract_pane_id(stats_split)
            if stats_pane:
                self.herdr.pane_run(stats_pane, self._hq_command("stats --watch"))
            ceo_blocked, replayed_lanes = self._launch_ceo_in_pane(ceo_pane, ceo_settings)
        self.ledger.record_event(
            "factory_up",
            {
                "workspace_id": ws_id,
                "ceo_pane": ceo_pane,
                "board_pane": board_pane,
                "beads_pane": beads_pane,
                "stats_pane": stats_pane,
                "ceo_settings": str(ceo_settings),
                "ceo_blocked": ceo_blocked,
                "pinned_top": pinned_top,
                "replayed_lanes": replayed_lanes,
            },
        )
        result = {
            "action": "started",
            "workspace_id": ws_id,
            "ceo_pane": ceo_pane,
            "board_pane": board_pane,
            "beads_pane": beads_pane,
            "stats_pane": stats_pane,
            "ceo_settings": str(ceo_settings),
            "ceo_blocked": ceo_blocked,
            "pinned_top": pinned_top,
            "replayed_lanes": replayed_lanes,
        }
        if not self.dry_run:
            try:
                result["wiki_hub"] = ensure_wiki_hub_synced(load_wiki_config(), auto_clone=True)
            except Exception:
                pass
        if with_proactive or self.proactive_config.enabled:
            result["proactive"] = self.up_proactive(hq_dir)
        if with_decisions:
            result["decisions"] = self.up_decisions(hq_dir, focus=False)
        if with_deployments:
            result["deployments"] = self.up_deployments(hq_dir, focus=False)
        return result

    @staticmethod
    def _jev_gate_override(lane: LaneRecord, gate_name: str) -> bool | None:
        gates = (lane.pipeline_meta or {}).get("experiment_jev_gates")
        if isinstance(gates, dict) and gate_name in gates:
            return bool(gates[gate_name])
        return None

    @staticmethod
    def _lane_brain_model(lane: LaneRecord) -> str:
        meta = lane.pipeline_meta or {}
        raw = str(meta.get("brain_model") or "").strip()
        return raw or MODEL_BRAIN

    def _maybe_upgrade_downgraded_models(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        repair_round: int,
    ) -> tuple[LaneRecord, bool, bool]:
        """Auto-upgrade Builder/Brain models by one tier when a lane hits VERDICT: FIX."""
        old_builder = lane.builder_model
        old_brain = self._lane_brain_model(lane)
        new_builder = promote_model_tier(old_builder, role="build")
        new_brain = promote_model_tier(old_brain, role="brain") if old_brain != MODEL_BRAIN else old_brain

        builder_upgraded = new_builder != old_builder
        brain_upgraded = new_brain != old_brain
        if not builder_upgraded and not brain_upgraded:
            return lane, False, False

        meta = dict(lane.pipeline_meta or {})
        if builder_upgraded and not str(meta.get("initial_builder_model") or "").strip():
            meta["initial_builder_model"] = old_builder
        if brain_upgraded:
            if not str(meta.get("initial_brain_model") or "").strip():
                meta["initial_brain_model"] = old_brain
            meta["brain_model"] = new_brain
            meta["brain_effort"] = model_effort_for(new_brain, default="high")
            meta["brain_upgrade_pending"] = True
        updates: dict[str, Any] = {"pipeline_meta": meta}
        if builder_upgraded:
            updates["builder_model"] = new_builder
        lane = self.ledger.update_lane(lane.lane_id, **updates)

        task_path = fdir / "task.json"
        task_data = read_json(task_path)
        if isinstance(task_data, dict):
            if builder_upgraded:
                if not str(task_data.get("initial_builder_model") or "").strip():
                    task_data["initial_builder_model"] = str(meta.get("initial_builder_model") or old_builder)
                task_data["builder_model"] = new_builder
                task_data["builder_effort"] = model_effort_for(new_builder, default="medium")
            if brain_upgraded:
                task_data["brain_model"] = new_brain
                task_data["brain_effort"] = model_effort_for(new_brain, default="high")
            write_json(task_path, task_data)

        self.ledger.record_event(
            "model_tier_upgrade",
            {
                "repair_round": repair_round,
                "initial_builder_model": str(meta.get("initial_builder_model") or old_builder),
                "builder_from": old_builder,
                "builder_to": new_builder,
                "builder_upgraded": builder_upgraded,
                "brain_from": old_brain,
                "brain_to": new_brain,
                "brain_upgraded": brain_upgraded,
                "reason": "review_fix_auto_upgrade",
            },
            lane_id=lane.lane_id,
        )
        return lane, builder_upgraded, brain_upgraded

    def _collect_lane_tokens_best_effort(self, lane: LaneRecord) -> None:
        try:
            agents = None
            if not self.dry_run and self.herdr.is_inside_herdr():
                try:
                    agents = self.herdr.agent_list()
                except Exception:
                    agents = None
            collect_lane_token_usage(
                self.ledger,
                lane,
                herdr_agents=agents,
                agy_brain_dir=self.agy_brain_dir,
            )
            if is_skill_telemetry_enabled():
                try:
                    collect_lane_skill_usage(
                        self.ledger,
                        lane,
                        herdr_agents=agents,
                        agy_brain_dir=self.agy_brain_dir,
                    )
                except Exception:
                    pass
        except Exception:
            pass

    def _rollback_uncommitted_spawn(
        self,
        *,
        repo_root: Path,
        wt_path: Path | None,
        branch: str | None,
        ws_id: str | None,
        worktree_created: bool,
        branch_created: bool,
    ) -> None:
        if ws_id:
            try:
                self.herdr.workspace_close(ws_id)
            except Exception:
                pass
        if worktree_created and wt_path is not None:
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt_path)],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=20.0,
                    check=False,
                )
            except Exception:
                pass
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            try:
                subprocess.run(
                    ["git", "worktree", "prune"],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
            except Exception:
                pass
        if branch_created and branch:
            try:
                subprocess.run(
                    ["git", "branch", "-D", branch],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
            except Exception:
                pass

    def resolve_spawn_build_host(
        self,
        repo_root: Path,
        issue_id: str,
        *,
        title: str = "",
        body: str = "",
        labels: Sequence[str] = (),
        build_host: str = "auto",
        proactive_cfg: ProactiveConfig | None = None,
        remote_snapshots: Sequence[RemoteHostSnapshot] | None = None,
        local_resources: HostResources | None = None,
    ) -> dict[str, Any]:
        """Resolve local vs remote build-host routing for `factory-ctl spawn`."""
        policy = resolve_repo_policy(repo_root)
        cfg = proactive_cfg or self._explicit_proactive_config or load_proactive_config()
        requested = str(build_host or "auto").strip() or "auto"
        requested_l = requested.lower()
        local_host_name = self.fleet_config.resolved_host_name()

        heavy_req = (
            detect_heavy_build_requirements(
                title or issue_id,
                repo=policy.repo_name,
                description=body,
                labels=labels,
                build_node_rules=cfg.build_node_rules,
            )
            if (cfg.heavy_build_routing or requested_l not in ("auto", "local"))
            else None
        )

        if requested_l == "local":
            return {
                "route": "local",
                "target_machine": "",
                "heavy_req": heavy_req,
                "fallback_used": False,
                "fallback_reason": "",
                "routed_by": "spawn_explicit_local",
            }

        if requested_l != "auto":
            if requested_l == local_host_name.lower():
                return {
                    "route": "local",
                    "target_machine": "",
                    "heavy_req": heavy_req,
                    "fallback_used": False,
                    "fallback_reason": "",
                    "routed_by": "spawn_explicit_local",
                }
            remote_repo_path = str(repo_root)
            snaps = list(remote_snapshots) if remote_snapshots is not None else []
            if not snaps and self.fleet_config.is_master():
                try:
                    snaps = collect_fleet_snapshots(
                        self.fleet_config,
                        include_beads=True,
                        include_skills=False,
                        include_tokens=False,
                        hc_binary=self.herdr.hc_binary,
                    )
                except Exception:
                    snaps = []
            repo_paths_map = gather_proactive_worker_repo_paths(snaps)
            resolved_rpath = (repo_paths_map.get(requested) or {}).get(policy.repo_name)
            if resolved_rpath:
                remote_repo_path = resolved_rpath
            return {
                "route": "remote",
                "target_machine": requested,
                "remote_repo_path": remote_repo_path,
                "heavy_req": heavy_req,
                "fallback_used": False,
                "fallback_reason": "",
                "routed_by": "spawn_explicit_remote",
            }

        if (
            heavy_req is None
            or not cfg.heavy_build_routing
            or not self.fleet_config.is_master()
            or os.environ.get("FACTORY_REMOTE_EXEC") == "1"
        ):
            return {
                "route": "local",
                "target_machine": "",
                "heavy_req": heavy_req,
                "fallback_used": False,
                "fallback_reason": "",
                "routed_by": "spawn_local",
            }

        snaps = list(remote_snapshots) if remote_snapshots is not None else []
        if remote_snapshots is None:
            try:
                snaps = collect_fleet_snapshots(
                    self.fleet_config,
                    include_beads=True,
                    include_skills=False,
                    include_tokens=False,
                    hc_binary=self.herdr.hc_binary,
                )
            except Exception:
                snaps = []

        online_workers = [s for s in snaps if s.ok and s.role == "worker" and s.machine]
        worker_names = [s.machine for s in online_workers]
        worker_res_map: dict[str, dict[str, Any]] = {
            s.machine: dict(s.host_resources) for s in online_workers if s.host_resources
        }
        worker_repo_paths = gather_proactive_worker_repo_paths(online_workers)
        snap_by_machine = {s.machine: s for s in online_workers}

        if local_resources is not None:
            local_res: HostResources | None = local_resources
        else:
            try:
                local_res = probe_host_resources()
            except Exception:
                local_res = None

        ranked = rank_workers_for_heavy_build(
            worker_names,
            heavy_req=heavy_req,
            worker_resources=worker_res_map,
            preferred_worker=cfg.preferred_worker,
        )
        for w_mach in ranked:
            snap = snap_by_machine[w_mach]
            active_count = sum(
                1 for ln in snap.lanes if ln.status not in ("DONE", "CLEANED", "CANCELLED", "HELD")
            )
            held_count = sum(1 for ln in snap.lanes if ln.status == "HELD")
            if snap.max_lanes is not None and snap.max_lanes > 0 and active_count >= snap.max_lanes:
                continue
            if snap.max_held_lanes is not None and held_count >= snap.max_held_lanes:
                continue
            w_rpath = (worker_repo_paths.get(w_mach) or {}).get(policy.repo_name)
            if not w_rpath:
                continue
            w_res_raw = worker_res_map.get(w_mach)
            w_res = HostResources.from_dict(w_res_raw) if w_res_raw else None
            if not worker_beats_local_for_heavy_build(
                w_mach,
                heavy_req=heavy_req,
                worker_res=w_res,
                local_res=local_res,
            ):
                continue
            return {
                "route": "remote",
                "target_machine": w_mach,
                "remote_repo_path": w_rpath,
                "heavy_req": heavy_req,
                "ranked_workers": list(ranked),
                "fallback_used": False,
                "fallback_reason": "",
                "routed_by": "spawn_auto",
            }

        if not heavy_req.fallback_to_master:
            return {
                "route": "blocked",
                "reason": "heavy_build_worker_unavailable",
                "heavy_req": heavy_req,
                "ranked_workers": list(ranked),
            }
        return {
            "route": "local",
            "target_machine": "",
            "heavy_req": heavy_req,
            "ranked_workers": list(ranked),
            "fallback_used": True,
            "fallback_reason": "no_eligible_high_cpu_worker_available",
            "routed_by": "spawn_auto",
        }

    def spawn(
        self,
        repo_path: str | Path,
        issue_id: str,
        *,
        title: str = "",
        body: str = "",
        user_note: str = "",
        labels: Sequence[str] = (),
        routing_meta: Mapping[str, Any] | None = None,
        requested_mode: str = "auto",
        lanes_opt: str = "auto",
        branch: str | None = None,
        worktree_base_dir: Path | None = None,
        use_herdr_worktree: bool = True,
        focus: bool = True,
        experiment_overrides: dict[str, str] | None = None,
        attach_herdr_if_reachable: bool = False,
    ) -> LaneRecord:
        lock_fp = None
        if not self.dry_run:
            lock_path = self.ledger.db_path.parent / "spawn.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fp = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            return self._spawn_locked(
                repo_path,
                issue_id,
                title=title,
                body=body,
                user_note=user_note,
                labels=labels,
                routing_meta=routing_meta,
                requested_mode=requested_mode,
                lanes_opt=lanes_opt,
                branch=branch,
                worktree_base_dir=worktree_base_dir,
                use_herdr_worktree=use_herdr_worktree,
                focus=focus,
                experiment_overrides=experiment_overrides,
                attach_herdr_if_reachable=attach_herdr_if_reachable,
            )
        finally:
            if lock_fp is not None:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fp.close()

    def _spawn_locked(
        self,
        repo_path: str | Path,
        issue_id: str,
        *,
        title: str = "",
        body: str = "",
        user_note: str = "",
        labels: Sequence[str] = (),
        routing_meta: Mapping[str, Any] | None = None,
        requested_mode: str = "auto",
        lanes_opt: str = "auto",
        branch: str | None = None,
        worktree_base_dir: Path | None = None,
        use_herdr_worktree: bool = True,
        focus: bool = True,
        experiment_overrides: dict[str, str] | None = None,
        attach_herdr_if_reachable: bool = False,
    ) -> LaneRecord:
        if self.ledger.active_lane_count() >= self.max_lanes:
            raise RuntimeError(
                f"Concurrency cap reached ({self.max_lanes} active lanes). Drain or finish a lane first."
            )
        if self.max_held_lanes is not None:
            held_now = self.ledger.held_lane_count()
            if held_now >= self.max_held_lanes:
                raise RuntimeError(
                    f"Held lane cap reached ({held_now}/{self.max_held_lanes} held lanes). "
                    "Resolve, resume, or cancel a held lane first."
                )

        policy = resolve_repo_policy(repo_path)
        repo_root = Path(policy.repo_root)
        existing_active = self.find_lane(issue_id, repo_root=repo_root)
        if existing_active is not None:
            raise RuntimeError(
                f"Lane {existing_active.lane_id} already exists for {issue_id} in {policy.repo_name}."
            )
        delivery_mode = effective_delivery_mode(policy, requested_mode)
        spawn_base = _resolve_spawn_base_with_retry(
            repo_root,
            policy.default_branch,
            fetch_timeout=DEFAULT_GIT_FETCH_TIMEOUT_S,
        )
        base_ref = spawn_base.base_ref
        base_sha = spawn_base.base_sha

        effective_labels: list[str] = [str(lbl).strip() for lbl in (labels or ()) if str(lbl or "").strip()]
        if not title:
            beads = _read_beads_issue(repo_root, issue_id)
            if not beads and has_onboarded_beads(repo_root):
                probe_issue, _probe_err, is_missing = _probe_beads_issue(repo_root, issue_id)
                if probe_issue:
                    beads = probe_issue
                elif is_missing:
                    sync_meta = self._sync_single_repo_beads_for_missing_issue(
                        repo_root,
                        policy.repo_name,
                        issue_id=issue_id,
                    )
                    beads = _read_beads_issue(repo_root, issue_id)
                    probe_err2: str | None = None
                    is_missing2 = False
                    if not beads:
                        probe_issue2, probe_err2, is_missing2 = _probe_beads_issue(repo_root, issue_id)
                        if probe_issue2:
                            beads = probe_issue2
                    if not self.dry_run:
                        self.ledger.record_event(
                            "spawn_beads_sync_retry",
                            {
                                "issue_id": issue_id,
                                "repo": policy.repo_name,
                                "role": self.fleet_config.role,
                                "recovered": bool(beads),
                                "sync": sync_meta,
                            },
                        )
                    if not beads and is_missing2 and self.fleet_config.is_worker():
                        raise RuntimeError(
                            f"Issue {issue_id} not found in {policy.repo_name} after targeted beads sync"
                            + (f": {probe_err2}" if probe_err2 else "")
                        )
            title = str(beads.get("title") or issue_id)
            if not body:
                body = str(beads.get("description") or "")
            raw_beads_labels = beads.get("labels")
            if isinstance(raw_beads_labels, Sequence) and not isinstance(raw_beads_labels, (str, bytes)):
                for lbl in raw_beads_labels:
                    lbl_s = str(lbl or "").strip()
                    if lbl_s and lbl_s not in effective_labels:
                        effective_labels.append(lbl_s)
        elif not effective_labels and has_onboarded_beads(repo_root):
            beads = _read_beads_issue(repo_root, issue_id)
            raw_beads_labels = beads.get("labels")
            if isinstance(raw_beads_labels, Sequence) and not isinstance(raw_beads_labels, (str, bytes)):
                for lbl in raw_beads_labels:
                    lbl_s = str(lbl or "").strip()
                    if lbl_s and lbl_s not in effective_labels:
                        effective_labels.append(lbl_s)

        clean_note = str(user_note or "").strip()
        effective_body = merge_body_with_user_note(body, clean_note)
        explicit_branch = str(branch or "").strip()
        if explicit_branch:
            branch_override: str | None = validate_feature_branch_name(
                explicit_branch,
                base_branch=policy.default_branch,
            )
        else:
            branch_override = extract_requested_branch_hint(
                title=title,
                body=effective_body,
                labels=effective_labels,
                base_branch=policy.default_branch,
            )
        merge_mode = extract_merge_mode_hint(body=effective_body, labels=effective_labels)
        try:
            proactive_cfg_for_routing = self._explicit_proactive_config or load_proactive_config()
            heavy_build_routing_enabled = bool(proactive_cfg_for_routing.heavy_build_routing)
            build_node_rules_for_routing = proactive_cfg_for_routing.build_node_rules
        except Exception:
            heavy_build_routing_enabled = True
            build_node_rules_for_routing = ()
        heavy_req = (
            detect_heavy_build_requirements(
                title,
                repo=policy.repo_name,
                description=effective_body,
                labels=effective_labels,
                build_node_rules=build_node_rules_for_routing,
            )
            if heavy_build_routing_enabled
            else None
        )
        routing_hints: dict[str, Any] | None = None
        if heavy_req is not None:
            local_res_for_hints: HostResources | None = None
            try:
                local_res_for_hints = probe_host_resources()
            except Exception:
                local_res_for_hints = None
            rm = routing_meta if isinstance(routing_meta, Mapping) else {}
            routing_hints = build_routing_hints(
                heavy_req,
                target_host=self.fleet_config.resolved_host_name(),
                host_resources=local_res_for_hints,
                fallback_used=bool(rm.get("fallback_used", False)),
                fallback_reason=str(rm.get("fallback_reason") or ""),
                routed_by=str(rm.get("routed_by") or "local_spawn"),
            )

        experiments_config = load_experiments_config(self.experiments_config_path)
        exp_res = assign_experiments(
            issue_id=issue_id,
            repo_name=policy.repo_name,
            config=experiments_config,
            overrides=experiment_overrides,
        )
        exp_effects = exp_res["effects"]
        jev_gate_overrides = dict(exp_effects.get("jev_gates") or {})
        prompt_variant = exp_effects.get("prompt_variant")

        brief_quality = _compute_brief_quality(title, effective_body)
        gate1 = self.jev.gate1_intake(
            issue_id=issue_id,
            title=title,
            body=effective_body,
            repo_name=policy.repo_name,
            computed={
                "delivery_style": policy.delivery_style,
                "has_ci": policy.has_ci,
                "validation_commands": policy.validation_commands,
                "brief_quality": brief_quality,
            },
            active_override=jev_gate_overrides.get("intake") if "intake" in jev_gate_overrides else None,
        )
        lane_count = int(gate1.decision["lanes"])
        brain_model = str(gate1.decision.get("brain_model") or MODEL_BRAIN)
        brain_effort = str(gate1.decision.get("brain_effort") or model_effort_for(brain_model, default="high"))
        builder_model = str(gate1.decision["builder_model"])
        builder_effort = str(gate1.decision.get("builder_effort") or model_effort_for(builder_model, default="medium"))
        if exp_effects.get("builder_model"):
            builder_model = str(exp_effects["builder_model"])
            builder_effort = model_effort_for(builder_model, default="medium")
        if exp_effects.get("brain_model"):
            brain_model = str(exp_effects["brain_model"])
            brain_effort = model_effort_for(brain_model, default="high")
        if lanes_opt in ("2", "3"):
            lane_count = int(lanes_opt)
        elif exp_effects.get("lanes") in (2, 3):
            lane_count = int(exp_effects["lanes"])

        factory_repo_root = self.prompts_dir.parents[3] if len(self.prompts_dir.parents) >= 4 and (self.prompts_dir.parents[3] / ".git").exists() else None
        pv_info = compute_pipeline_version(
            self.prompts_dir,
            active_gates=self.jev.active_gates,
            experiments_config=experiments_config,
            repo_root=factory_repo_root,
        )
        record_pipeline_version(self.ledger, pv_info)
        pipeline_version = str(pv_info["version"])
        pipeline_meta = {
            **pv_info,
            "brain_model": brain_model,
            "brain_effort": brain_effort,
            "initial_builder_model": builder_model,
            "experiment_jev_gates": jev_gate_overrides,
            "experiment_details": exp_res["details"],
            "git_freshness": spawn_base.to_dict(),
        }
        if routing_hints is not None:
            pipeline_meta["routing_hints"] = routing_hints
        if merge_mode:
            pipeline_meta["merge_mode"] = merge_mode

        wt_root = worktree_base_dir or (Path.home() / ".herdr/worktrees")
        wt_root.mkdir(parents=True, exist_ok=True)
        base_lane_id = _make_lane_id(policy.repo_name, issue_id)
        lane_id, lane_attempt = self._allocate_lane_id(base_lane_id, wt_root=wt_root)
        branch = _allocate_lane_branch(
            repo_root,
            issue_id,
            attempt=lane_attempt,
            branch_override=branch_override,
            base_branch=policy.default_branch,
        )
        wt_path = (wt_root / lane_id).resolve()

        ws_id: str | None = None
        root_pane: str | None = None
        branch_existed_before = (
            subprocess.run(
                ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                cwd=str(repo_root),
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        wt_existed_before = wt_path.exists()
        lane_committed = False
        prev_sigterm = None
        installed_sigterm = False
        if not self.dry_run and threading.current_thread() is threading.main_thread():
            def _handle_spawn_sigterm(_signum: int, _frame: Any) -> None:
                raise SystemExit(143)
            try:
                prev_sigterm = signal.signal(signal.SIGTERM, _handle_spawn_sigterm)
                installed_sigterm = True
            except (ValueError, OSError):
                installed_sigterm = False
        try:
            herdr_ready = self._herdr_ready_for_worktree(attach_if_reachable=attach_herdr_if_reachable)
            if use_herdr_worktree and not self.dry_run and herdr_ready:
                try:
                    wt_res = self.herdr.worktree_create(
                        cwd=str(repo_root),
                        branch=branch,
                        base=base_ref,
                        label=lane_id,
                        path=str(wt_path),
                        focus=focus,
                    )
                except HerdrError as exc:
                    enriched = _append_corrupted_python_hook_hint(repo_root, str(exc))
                    if enriched != str(exc):
                        raise HerdrError(enriched, returncode=exc.returncode, stderr=exc.stderr) from exc
                    raise
                ws_id = _extract_workspace_id(wt_res)
                root_pane = _extract_pane_id(wt_res)
            else:
                proc = subprocess.run(
                    ["git", "worktree", "add", str(wt_path), "-b", branch, base_sha],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
                    raise RuntimeError(
                        _append_corrupted_python_hook_hint(repo_root, f"git worktree add failed: {detail}")
                    )
                if self.dry_run:
                    ws_res = self.herdr.worktree_create(
                        cwd=str(repo_root),
                        branch=branch,
                        base=base_ref,
                        label=lane_id,
                        path=str(wt_path),
                        focus=False,
                    )
                    ws_id = _extract_workspace_id(ws_res)
                    root_pane = _extract_pane_id(ws_res)

            copied_includes = copy_worktree_includes(repo_root, wt_path, policy.worktree_include_files)

            pi_run_id = None
            if not self.dry_run:
                pi_run_id = self.pi_team.start_run(str(wt_path), issue_id, delivery_mode)

            fdir = factory_dir(wt_path)
            prompts_map = {
                "ceo": str(resolve_prompt_path(self.prompts_dir, "ceo.md", prompt_variant=prompt_variant)),
                "orchestrator": str(resolve_prompt_path(self.prompts_dir, "orchestrator.md", prompt_variant=prompt_variant)),
                "brain": str(resolve_prompt_path(self.prompts_dir, "brain.md", prompt_variant=prompt_variant)),
                "builder": str(resolve_prompt_path(self.prompts_dir, "builder.md", prompt_variant=prompt_variant)),
            }
            task_payload = {
                "lane_id": lane_id,
                "issue_id": issue_id,
                "title": title,
                "body": effective_body,
                "repo_root": str(repo_root),
                "repo_name": policy.repo_name,
                "worktree_path": str(wt_path),
                "branch": branch,
                "base_branch": policy.default_branch,
                "base_ref": spawn_base.base_ref,
                "base_sha": base_sha,
                "git_freshness": spawn_base.to_dict(),
                "delivery_mode": delivery_mode,
                "repo_policy": policy.to_dict(),
                "lanes": lane_count,
                "brief_quality": brief_quality,
                "brain_model": brain_model,
                "brain_effort": brain_effort,
                "initial_builder_model": builder_model,
                "builder_model": builder_model,
                "builder_effort": builder_effort,
                "jev_gate1": gate1.to_dict(),
                "pipeline_version": pipeline_version,
                "experiments": exp_res["assignments"],
                "prompt_variant": prompt_variant,
                "copied_includes": copied_includes,
                "pi_run_id": pi_run_id,
                "budgets": {
                    "max_repairs_per_finding": MAX_REPAIRS_PER_FINDING,
                    "max_total_rounds": MAX_TOTAL_ROUNDS,
                    "rotate_after_round": ROTATE_AFTER_ROUND,
                },
                "prompts": prompts_map,
            }
            if clean_note:
                task_payload["user_note"] = clean_note
            if routing_hints is not None:
                task_payload["routing_hints"] = routing_hints
            if merge_mode:
                task_payload["merge_mode"] = merge_mode
            write_json(fdir / "task.json", task_payload)

            orch_pane: str | None = None
            brain_pane: str | None = None
            build_pane: str | None = None
            startup_blocked: list[str] = []

            if root_pane:
                orch_pane, brain_pane, build_pane, startup_blocked = self._start_lane_panes(
                    lane_id=lane_id,
                    wt_path=wt_path,
                    root_pane=root_pane,
                    lane_count=lane_count,
                    brain_model=brain_model,
                    brain_effort=brain_effort,
                    builder_model=builder_model,
                    builder_effort=builder_effort,
                    repo_name=policy.repo_name,
                    repo_root=repo_root,
                    attach_herdr_if_reachable=attach_herdr_if_reachable,
                )

            lane = self.ledger.create_lane(
                lane_id=lane_id,
                issue_id=issue_id,
                repo_root=str(repo_root),
                repo_name=policy.repo_name,
                worktree_path=str(wt_path),
                branch=branch,
                base_branch=policy.default_branch,
                base_sha=base_sha,
                delivery_mode=delivery_mode,
                delivery_style=policy.delivery_style,
                lane_count=lane_count,
                builder_model=builder_model,
                workspace_id=ws_id,
                orch_pane=orch_pane,
                brain_pane=brain_pane,
                build_pane=build_pane,
                pi_run_id=pi_run_id,
                pipeline_version=pipeline_version,
                pipeline_meta=pipeline_meta,
                experiments=exp_res["assignments"],
                prompt_variant=prompt_variant,
            )
            lane_committed = True
        except BaseException:
            if installed_sigterm:
                try:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                except (ValueError, OSError):
                    pass
            wt_created_now = (not wt_existed_before) and wt_path.exists()
            branch_created_now = (not branch_existed_before) and (
                subprocess.run(
                    ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                    cwd=str(repo_root),
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            )
            if not lane_committed and (wt_created_now or branch_created_now or ws_id):
                self._rollback_uncommitted_spawn(
                    repo_root=repo_root,
                    wt_path=wt_path,
                    branch=branch,
                    ws_id=ws_id,
                    worktree_created=wt_created_now,
                    branch_created=branch_created_now,
                )
            raise
        finally:
            if installed_sigterm and prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except (ValueError, OSError):
                    pass
        if startup_blocked:
            only_bootstrap_pending = set(startup_blocked).issubset(self._last_startup_bootstrap_pending)
            meta = dict(lane.pipeline_meta or {})
            meta["startup_intake_pending"] = True
            meta["startup_blocked_panes"] = list(startup_blocked)
            meta["startup_recovery_attempts"] = 0
            meta.pop("startup_recovery_last_at", None)
            if only_bootstrap_pending:
                msg = (
                    f"Waiting for AGY model/experiment bootstrap on {', '.join(startup_blocked)} "
                    f"in workspace {ws_id or lane_id} before sending initial intake prompt"
                )
                meta["startup_bootstrap_pending"] = True
                lane = self.ledger.update_lane(
                    lane_id,
                    status="RUN",
                    blocker_summary=msg,
                    failure_category=None,
                    pipeline_meta=meta,
                )
                self.ledger.record_event(
                    "lane_startup_bootstrap_pending",
                    {
                        "stage": "plan",
                        "status": "RUN",
                        "panes": list(startup_blocked),
                        "detail": msg,
                    },
                    lane_id=lane_id,
                )
            else:
                msg = (
                    f"Startup prompt (e.g. workspace trust) blocked {', '.join(startup_blocked)} in workspace {ws_id or lane_id}. "
                    f"Approve in Herdr, then run: factory-ctl resume {lane_id}"
                )
                meta.pop("startup_bootstrap_pending", None)
                lane = self.ledger.update_lane(
                    lane_id,
                    status="NEEDS_USER",
                    blocker_summary=msg,
                    failure_category="startup_blocked",
                    pipeline_meta=meta,
                )
                self.ledger.record_event(
                    "lane_failed",
                    {
                        "stage": "plan",
                        "status": "NEEDS_USER",
                        "failure_category": "startup_blocked",
                        "failure": msg,
                    },
                    lane_id=lane_id,
                )
                for blocked_name in startup_blocked:
                    b_role = "orch" if blocked_name.startswith("orch-") else ("build" if blocked_name.startswith("build-") else "brain")
                    b_pane = orch_pane if b_role == "orch" else (build_pane if b_role == "build" else brain_pane)
                    b_model = self._expected_pane_model(lane, b_role)
                    b_st = self._pane_agy_bootstrap_status(b_pane, expected_model=b_model) if b_pane else {}
                    pane_excerpt = ""
                    if not b_st.get("excerpt") and b_pane and not self.dry_run:
                        try:
                            raw_pane = self.herdr.agent_read(b_pane, lines=40)
                        except Exception:
                            raw_pane = ""
                        if isinstance(raw_pane, str) and raw_pane.strip():
                            pane_excerpt = summarize_blocked_pane_output(raw_pane, fallback="")
                            if not pane_excerpt:
                                tail_lines = [ln.strip() for ln in raw_pane.splitlines() if ln.strip()]
                                pane_excerpt = " | ".join(tail_lines[-5:])[:300]
                    start_reason = self._last_startup_blocked_reasons.get(blocked_name, "")
                    err_meta: dict[str, Any] = {"source": "spawn", "target": blocked_name}
                    if pane_excerpt:
                        err_meta["pane_excerpt"] = pane_excerpt[:300]
                    if start_reason:
                        err_meta["start_error"] = start_reason[:300]
                    self._record_agy_startup_error(
                        lane,
                        role=b_role,
                        pane_id=b_pane or "",
                        error_kind=self._classify_bootstrap_error_kind(b_st, default="startup_blocked"),
                        status_dict=b_st,
                        expected_model=b_model,
                        recovered=False,
                        excerpt=str(b_st.get("excerpt") or pane_excerpt or start_reason or msg)[:500],
                        meta=err_meta,
                    )
        elif root_pane:
            if orch_pane:
                self.herdr.agent_prompt(
                    _agent_name("orch", lane_id),
                    f"Load {prompts_map['orchestrator']}. Read {fdir / 'task.json'} intake",
                    wait=False,
                )
            elif brain_pane:
                self.herdr.agent_prompt(
                    _agent_name("brain", lane_id),
                    f"Load {prompts_map['brain']}. Read {fdir / 'task.json'} intake",
                    wait=False,
                )
        if not startup_blocked:
            lead_role = "orch" if (orch_pane or lane_count == 3) else "brain"
            lead_model = MODEL_ORCHESTRATOR if lead_role == "orch" else brain_model
            lead_pane = orch_pane if lead_role == "orch" else brain_pane
            self.ledger.start_agent_task(
                lane_id=lane_id,
                role=lead_role,
                stage="plan",
                action="intake",
                model=lead_model,
                pane_id=lead_pane,
            )
        self.ledger.record_event("lane_spawned", {**task_payload, "startup_blocked": startup_blocked}, lane_id=lane_id)
        if spawn_base.fallback_used:
            self.ledger.record_event(
                "spawn_base_fallback",
                {
                    "lane_id": lane_id,
                    "issue_id": issue_id,
                    "repo": policy.repo_name,
                    "base_ref": spawn_base.base_ref,
                    "base_sha": spawn_base.base_sha,
                    "source": spawn_base.source,
                    "fetch_error": spawn_base.fetch_error,
                    "primary_behind_count": spawn_base.primary_behind_count,
                    "primary_dirty": spawn_base.primary_dirty,
                    "warning": spawn_base.warning,
                },
                lane_id=lane_id,
            )
        self.ledger.resolve_proactive_proposals(
            issue_id=issue_id,
            repo=policy.repo_name,
            status="spawned",
            lane_id=lane_id,
        )
        self.ledger.resolve_alerts(
            issue_id=issue_id,
            repo=policy.repo_name,
            exclude_sources=LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES,
            resolved_by="lane_spawned",
        )
        if spawn_base.fetch_attempted and spawn_base.fetch_ok is False:
            self.ledger.open_alert(
                f"Spawn base fallback for {policy.repo_name}/{lane_id}",
                body=spawn_base.warning,
                lane_id=lane_id,
                source="git_freshness_fallback",
                issue_id=issue_id,
                repo=policy.repo_name,
                repo_path=str(repo_root),
                dedupe_key=f"git_freshness:fallback:{policy.repo_name}:{lane_id}",
            )
        self.ledger.record_event(
            "stage_transition",
            {"from_stage": None, "to_stage": "plan", "status": lane.status, "reason": "spawn"},
            lane_id=lane_id,
        )
        self.ensure_watch_running_best_effort()
        return lane

    def _start_lane_panes(
        self,
        *,
        lane_id: str,
        wt_path: Path,
        root_pane: str,
        lane_count: int,
        builder_model: str,
        builder_effort: str,
        brain_model: str = MODEL_BRAIN,
        brain_effort: str | None = None,
        repo_name: str | None = None,
        repo_root: str | Path | None = None,
        attach_herdr_if_reachable: bool = False,
        workspace_id: str | None = None,
        existing_orch_pane: str | None = None,
        existing_brain_pane: str | None = None,
        existing_build_pane: str | None = None,
        existing_panes: dict[str, str] | None = None,
        resume_sessions: dict[str, str | None] | None = None,
    ) -> tuple[str | None, str | None, str | None, list[str]]:
        orch_pane: str | None = existing_panes.get("orch") if existing_panes else None
        brain_pane: str | None = existing_panes.get("brain") if existing_panes else None
        build_pane: str | None = existing_panes.get("build") if existing_panes else None
        blocked_entries: list[tuple[str, str]] = []

        live_by_pane: dict[str, dict[str, Any]] = {}
        open_workspace_panes: set[str] = set()
        if not self.dry_run and self._herdr_ready_for_worktree(attach_if_reachable=attach_herdr_if_reachable):
            try:
                for agent in self.herdr.agent_list():
                    if _is_live_coding_agent(agent) and agent.get("pane_id"):
                        live_by_pane[str(agent["pane_id"])] = agent
            except Exception:
                pass
            if workspace_id:
                try:
                    for pane in self.herdr.pane_list(workspace_id):
                        if isinstance(pane, dict) and pane.get("pane_id"):
                            open_workspace_panes.add(str(pane["pane_id"]))
                except Exception:
                    pass

        def _reusable_pane(candidate: str | None, used: set[str]) -> str | None:
            if not candidate or candidate in used:
                return None
            if candidate in live_by_pane or candidate in open_workspace_panes:
                return candidate
            return None

        used_panes: set[str] = set()
        if lane_count == 3:
            orch_pane = (
                (existing_panes.get("orch") if existing_panes else None)
                or _reusable_pane(existing_orch_pane, used_panes)
                or root_pane
            )
            if orch_pane:
                used_panes.add(orch_pane)
            brain_pane = (
                (existing_panes.get("brain") if existing_panes else None)
                or _reusable_pane(existing_brain_pane, used_panes)
            )
            if not brain_pane and orch_pane:
                split_brain = self.herdr.pane_split(orch_pane, direction="right", cwd=str(wt_path), focus=False)
                brain_pane = _extract_pane_id(split_brain)
            if brain_pane:
                used_panes.add(brain_pane)
            build_pane = (
                (existing_panes.get("build") if existing_panes else None)
                or _reusable_pane(existing_build_pane, used_panes)
            )
            if not build_pane and orch_pane:
                split_build = self.herdr.pane_split(orch_pane, direction="down", cwd=str(wt_path), focus=False)
                build_pane = _extract_pane_id(split_build)
            if build_pane:
                used_panes.add(build_pane)
        else:
            brain_pane = (
                (existing_panes.get("brain") if existing_panes else None)
                or _reusable_pane(existing_brain_pane, used_panes)
                or root_pane
            )
            if brain_pane:
                used_panes.add(brain_pane)
            build_pane = (
                (existing_panes.get("build") if existing_panes else None)
                or _reusable_pane(existing_build_pane, used_panes)
            )
            if not build_pane and brain_pane:
                split_build = self.herdr.pane_split(brain_pane, direction="right", cwd=str(wt_path), focus=False)
                build_pane = _extract_pane_id(split_build)
            if build_pane:
                used_panes.add(build_pane)

        lane_settings = self._write_lane_settings(wt_path, repo_name=repo_name, repo_root=repo_root)
        add_dir_args = _lane_add_dir_args(repo_root)
        eff_brain = brain_effort or model_effort_for(brain_model, default="high")
        agy_home = self._agy_home()
        sessions_map = resume_sessions or {}
        specs: list[tuple[str | None, str, list[str]]] = [
            (
                orch_pane,
                _agent_name("orch", lane_id),
                build_agy_resume_args(
                    _build_agy_pane_args(
                        model=MODEL_ORCHESTRATOR,
                        effort=model_effort_for(MODEL_ORCHESTRATOR, default="xhigh"),
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("orch", lane_id)),
                    ),
                    sessions_map.get("orch"),
                    agy_home=agy_home,
                ),
            ),
            (
                brain_pane,
                _agent_name("brain", lane_id),
                build_agy_resume_args(
                    _build_agy_pane_args(
                        model=brain_model,
                        effort=eff_brain,
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("brain", lane_id)),
                    ),
                    sessions_map.get("brain"),
                    agy_home=agy_home,
                ),
            ),
            (
                build_pane,
                _agent_name("build", lane_id),
                build_agy_resume_args(
                    _build_agy_pane_args(
                        model=builder_model,
                        effort=builder_effort,
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("build", lane_id)),
                    ),
                    sessions_map.get("build"),
                    agy_home=agy_home,
                ),
            ),
        ]
        bootstrap_pending_panes: set[str] = set()
        blocked_reasons: dict[str, str] = {}
        raw_stagger = os.environ.get("FACTORY_AGY_PANE_STAGGER_SECONDS")
        if raw_stagger is not None:
            stagger_s = self._env_float("FACTORY_AGY_PANE_STAGGER_SECONDS", AGY_PANE_STAGGER_SECONDS, minimum=0.0)
        elif isinstance(self.herdr, HerdrClient) and not self.dry_run and not self.herdr.dry_run:
            stagger_s = AGY_PANE_STAGGER_SECONDS
        else:
            stagger_s = 0.0
        started_panes = 0
        pane_models = {
            orch_pane: MODEL_ORCHESTRATOR,
            brain_pane: brain_model,
            build_pane: builder_model,
        }
        for pane_id, name, args in specs:
            if not pane_id:
                continue
            existing = live_by_pane.get(pane_id)
            if existing is not None:
                if existing.get("agent_status") == "blocked" or existing.get("status") == "blocked":
                    blocked_entries.append((pane_id, name))
                    blocked_reasons[name] = f"agent_not_ready: {name} already blocked"
                continue
            if started_panes > 0 and stagger_s > 0:
                time.sleep(stagger_s)
            try:
                self.herdr.agent_start(name, kind="agy", pane_id=pane_id, args=args)
                started_panes += 1
            except HerdrError as exc:
                started_panes += 1
                err_text = f"{exc} {exc.stderr}".lower()
                if "agy bootstrap incomplete" in err_text:
                    bootstrap_pending_panes.add(pane_id)
                    blocked_entries.append((pane_id, name))
                    blocked_reasons[name] = str(exc).strip()[:300]
                elif "agent_not_ready" in err_text or "blocked during startup" in err_text:
                    blocked_entries.append((pane_id, name))
                    blocked_reasons[name] = str(exc).strip()[:300]
                else:
                    raise
        if blocked_entries and not self.dry_run:
            still_blocked: list[tuple[str, str]] = []
            for pane_id, name in blocked_entries:
                st = self._pane_agent_status(pane_id, name)
                if pane_id in bootstrap_pending_panes:
                    if st == "blocked":
                        bootstrap_pending_panes.discard(pane_id)
                        still_blocked.append((pane_id, name))
                        continue
                    if st in ("idle", "working", "done") and self._is_pane_agy_bootstrap_ready(
                        pane_id, expected_model=pane_models.get(pane_id)
                    ):
                        bootstrap_pending_panes.discard(pane_id)
                        continue
                    still_blocked.append((pane_id, name))
                    continue
                if st in ("idle", "working", "done"):
                    continue
                still_blocked.append((pane_id, name))
            blocked_entries = still_blocked
        self._last_startup_bootstrap_pending = {
            name for pane_id, name in blocked_entries if pane_id in bootstrap_pending_panes
        }
        blocked_names = {name for _pane_id, name in blocked_entries}
        self._last_startup_blocked_reasons = {
            name: reason for name, reason in blocked_reasons.items() if name in blocked_names and reason
        }
        blocked = [name for _pane_id, name in blocked_entries]
        return orch_pane, brain_pane, build_pane, blocked

    @staticmethod
    def is_resumable_lane(lane: LaneRecord) -> bool:
        return _is_resumable_lane(lane)

    def _allocate_lane_id(
        self,
        base_lane_id: str,
        *,
        wt_root: Path | None = None,
    ) -> tuple[str, int]:
        attempt = 1
        while True:
            candidate = base_lane_id if attempt == 1 else f"{base_lane_id}-{attempt}"
            existing = self.ledger.get_lane(candidate)
            if existing is not None:
                if existing.status not in {"CLEANED", "CANCELLED"}:
                    raise RuntimeError(f"Lane {candidate} already exists in factory ledger.")
                attempt += 1
                continue
            if wt_root is not None and (wt_root / candidate).exists():
                attempt += 1
                continue
            return candidate, attempt

    def find_lane(self, target: str, *, repo_root: Path | None = None) -> LaneRecord | None:
        direct = self.ledger.get_lane(target)
        if direct is not None and _is_resumable_lane(direct):
            return direct
        resolved_root = str(repo_root.resolve()) if repo_root else None
        for ln in reversed(self.ledger.list_lanes(active_only=False)):
            if not _is_resumable_lane(ln):
                continue
            if ln.issue_id == target and (resolved_root is None or ln.repo_root == resolved_root):
                return ln
        return None

    def _find_lane_by_target(self, target: str) -> LaneRecord | None:
        direct = self.find_lane(target)
        if direct is not None:
            return direct
        try:
            target_path = Path(target).expanduser().resolve()
        except OSError:
            return None
        for ln in reversed(self.ledger.list_lanes(active_only=False)):
            if not _is_resumable_lane(ln):
                continue
            try:
                wt_path = Path(ln.worktree_path).expanduser().resolve()
            except OSError:
                continue
            if target_path == wt_path or wt_path in target_path.parents:
                return ln
        return None

    def advance_lane(self, target: str) -> LaneRecord | None:
        lane = self._find_lane_by_target(target)
        if lane is None:
            return None
        statuses, _, ceo_status = self._collect_herdr_agent_state()
        if ceo_status is not None:
            self._last_ceo_status = ceo_status
        wt = Path(lane.worktree_path)
        fdir = wt / FACTORY_DIR_NAME
        if lane.stage == "implement" and (fdir / "candidate.json").is_file() and lane.build_pane:
            statuses.pop(lane.build_pane, None)
        elif lane.stage == "review":
            cand_raw = read_json(fdir / "candidate.json") or {}
            cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
            last_sha = (lane.last_candidate_sha or "").strip().lower()
            verdict = parse_review(wt)
            already_passed = (
                bool(cand_sha)
                and verdict is not None
                and verdict.verdict == "PASS"
                and (verdict.candidate_sha256 or "").strip().lower() == cand_sha
            )
            if cand_sha and cand_sha != last_sha and not already_passed:
                if lane.build_pane:
                    statuses.pop(lane.build_pane, None)
            elif verdict is not None and lane.brain_pane:
                statuses.pop(lane.brain_pane, None)
        elif lane.stage == "deliver" and lane.build_pane:
            if (fdir / "delivery.json").is_file():
                statuses.pop(lane.build_pane, None)
            else:
                cand_raw = read_json(fdir / "candidate.json") or {}
                cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
                last_sha = (lane.last_candidate_sha or "").strip().lower()
                if cand_sha and cand_sha != last_sha:
                    verdict = parse_review(wt)
                    already_passed = (
                        verdict is not None
                        and verdict.verdict == "PASS"
                        and (verdict.candidate_sha256 or "").strip().lower() == cand_sha
                    )
                    if not already_passed:
                        statuses.pop(lane.build_pane, None)
        updated = self.process_lane(lane, agent_statuses=statuses)
        if updated.stage == "done" and updated.status == "DONE":
            updated = self._process_done_cleanup(updated)
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    def _resume_nudge(self, lane: LaneRecord) -> tuple[str | None, str]:
        fdir = Path(lane.worktree_path) / FACTORY_DIR_NAME
        if (fdir / "blocker.json").exists():
            if lane.orch_pane:
                return _agent_name("orch", lane.lane_id), f"Load {self.prompts_dir / 'orchestrator.md'}. Read {fdir / 'blocker.json'} resume"
            return _agent_name("brain", lane.lane_id), f"Load {self.prompts_dir / 'brain.md'}. Read {fdir / 'blocker.json'} resume"
        if lane.stage == "implement":
            artifact = fdir / "review.md" if lane.repair_rounds > 0 and (fdir / "review.md").exists() else fdir / "plan.md"
            verb = "repair" if lane.repair_rounds > 0 else "implement"
            return _agent_name("build", lane.lane_id), f"Load {self.prompts_dir / 'builder.md'}. Read {artifact} {verb}"
        if lane.stage == "review":
            return _agent_name("brain", lane.lane_id), f"Load {self.prompts_dir / 'brain.md'}. Read {fdir / 'diff.patch'} review"
        if lane.stage == "deliver":
            delivery_doc = read_json(fdir / "delivery.json") or {}
            if (fdir / "ci_failure.json").exists() and delivery_doc.get("status") in ("ci_failed", "ci_timeout"):
                return _agent_name("build", lane.lane_id), f"Load {self.prompts_dir / 'builder.md'}. Read {fdir / 'ci_failure.json'} fix_ci"
            return _agent_name("build", lane.lane_id), f"Load {self.prompts_dir / 'builder.md'}. Read {fdir / 'review.md'} deliver"
        if lane.stage == "closeout":
            return _agent_name("brain", lane.lane_id), f"Load {self.prompts_dir / 'brain.md'}. Read {fdir / 'delivery.json'} closeout"
        if lane.orch_pane:
            return _agent_name("orch", lane.lane_id), f"Load {self.prompts_dir / 'orchestrator.md'}. Read {fdir / 'task.json'} resume"
        return _agent_name("brain", lane.lane_id), f"Load {self.prompts_dir / 'brain.md'}. Read {fdir / 'task.json'} plan"

    def resume(
        self,
        target: str,
        *,
        repo_path: str | Path | None = None,
        focus: bool = True,
        requested_mode: str = "auto",
        lanes_opt: str = "auto",
        worktree_base_dir: Path | None = None,
        use_herdr_worktree: bool = True,
        user_note: str = "",
    ) -> dict[str, Any]:
        """Resume an existing factory lane or adopt/spawn a lane for an existing Bead."""
        clean_note = str(user_note or "").strip()
        repo_root: Path | None = None
        if repo_path is not None:
            try:
                repo_root = Path(resolve_repo_policy(repo_path).repo_root)
            except ValueError:
                repo_root = None

        lane = self.find_lane(target, repo_root=repo_root)
        if lane is not None:
            wt_path = Path(lane.worktree_path)
            if not wt_path.exists():
                raise RuntimeError(
                    f"Worktree for lane {lane.lane_id} is missing at {wt_path}; inspect git worktree list before recreating."
                )
            cleanup_audit_path = wt_path / FACTORY_DIR_NAME / "cleanup_audit.json"
            cleanup_held = lane.status == "DONE" and (
                is_cleanup_hold(lane)
                or (lane.blocker_summary or "").strip().startswith("cleanup_retry")
                or cleanup_audit_path.is_file()
            )
            if cleanup_held:
                cleanup_audit_path.unlink(missing_ok=True)
                lane = self.ledger.update_lane(
                    lane.lane_id,
                    blocker_summary=None,
                    last_ceo_wake_key=None,
                    last_ceo_wake_at=None,
                    ceo_wake_retries=0,
                    ceo_wake_pending=0,
                )
                self._drop_ceo_inbox_lane(lane.lane_id)
                self._resolve_lane_alerts(lane.lane_id, resolved_by="lane_resumed")
                try:
                    self._publish_sidebar_stats()
                except Exception:
                    pass
                self.ledger.record_event(
                    "lane_resumed",
                    {"reopened": False, "nudge_target": None, "startup_blocked": [], "cleanup_audit_cleared": True},
                    lane_id=lane.lane_id,
                )
                return {
                    "action": "resumed_lane",
                    "reopened": False,
                    "startup_blocked": [],
                    "cleanup_audit_cleared": True,
                    "lane": lane.to_dict(),
                }
            live_names: set[str] = set()
            live_panes: set[str] = set()
            if not self.dry_run and self.herdr.is_inside_herdr():
                try:
                    for agent in self.herdr.agent_list():
                        if _is_live_coding_agent(agent):
                            if agent.get("name"):
                                live_names.add(str(agent["name"]))
                            if agent.get("pane_id"):
                                live_panes.add(str(agent["pane_id"]))
                except Exception:
                    pass
            expected_roles: list[tuple[str, str | None]] = [
                (_agent_name("brain", lane.lane_id), lane.brain_pane),
                (_agent_name("build", lane.lane_id), lane.build_pane),
            ]
            if lane.lane_count == 3:
                expected_roles.append((_agent_name("orch", lane.lane_id), lane.orch_pane))
            all_alive = all(
                (pane_id in live_panes) if pane_id else (name in live_names)
                for name, pane_id in expected_roles
            )
            reopened = False
            startup_blocked: list[str] = []
            bootstrap_pending_names: list[str] = []
            if not all_alive and (self.dry_run or self.herdr.is_inside_herdr()):
                resume_sessions: dict[str, str | None] = {
                    "orch": self._resolve_lane_resume_session(lane, "orch", pane_id=lane.orch_pane) if lane.lane_count == 3 else None,
                    "brain": self._resolve_lane_resume_session(lane, "brain", pane_id=lane.brain_pane),
                    "build": self._resolve_lane_resume_session(lane, "build", pane_id=lane.build_pane),
                }
                existing_panes: dict[str, str] = {}
                if not self.dry_run and lane.workspace_id:
                    try:
                        ws_panes = self.herdr.pane_list(lane.workspace_id)
                        ws_pane_ids = {
                            str(p["pane_id"])
                            for p in ws_panes
                            if isinstance(p, dict) and p.get("pane_id")
                        }
                        for role_key, tracked_pane in (
                            ("orch", lane.orch_pane),
                            ("brain", lane.brain_pane),
                            ("build", lane.build_pane),
                        ):
                            if tracked_pane and tracked_pane in ws_pane_ids:
                                existing_panes[role_key] = tracked_pane
                    except Exception:
                        existing_panes = {}

                if existing_panes:
                    ws_id = lane.workspace_id
                    if focus and ws_id:
                        try:
                            self.herdr.workspace_focus(ws_id)
                        except Exception:
                            pass
                    root_pane = (
                        existing_panes.get("orch")
                        or existing_panes.get("brain")
                        or existing_panes.get("build")
                    )
                else:
                    wt_res = self.herdr.worktree_open(
                        cwd=lane.repo_root,
                        path=str(wt_path),
                        label=lane.lane_id,
                        focus=focus,
                    )
                    ws_id = _extract_workspace_id(wt_res) or lane.workspace_id
                    root_pane = _extract_pane_id(wt_res)

                if root_pane:
                    effort = model_effort_for(lane.builder_model, default="medium")
                    lane_brain_model = self._lane_brain_model(lane)
                    orch_p, brain_p, build_p, startup_blocked = self._start_lane_panes(
                        lane_id=lane.lane_id,
                        wt_path=wt_path,
                        root_pane=root_pane,
                        lane_count=lane.lane_count,
                        brain_model=lane_brain_model,
                        brain_effort=model_effort_for(lane_brain_model, default="high"),
                        builder_model=lane.builder_model,
                        builder_effort=effort,
                        repo_name=lane.repo_name,
                        repo_root=lane.repo_root,
                        workspace_id=ws_id,
                        existing_orch_pane=lane.orch_pane,
                        existing_brain_pane=lane.brain_pane,
                        existing_build_pane=lane.build_pane,
                        existing_panes=existing_panes or None,
                        resume_sessions=resume_sessions,
                    )
                    next_status = "NEEDS_USER" if startup_blocked else ("RUN" if lane.status not in ("DONE", "CLEANED") else lane.status)
                    blocker_msg = (
                        f"Startup prompt blocked {', '.join(startup_blocked)} in workspace {ws_id or lane.lane_id}; approve in Herdr then run factory-ctl resume {lane.lane_id}"
                        if startup_blocked
                        else None
                    )
                    resume_updates: dict[str, Any] = {
                        "workspace_id": ws_id,
                        "orch_pane": orch_p,
                        "brain_pane": brain_p,
                        "build_pane": build_p,
                        "status": next_status,
                        "blocker_summary": blocker_msg,
                    }
                    if startup_blocked:
                        resume_updates["failure_category"] = "startup_blocked"
                        resume_fdir = factory_dir(wt_path)
                        if (
                            lane.stage == "plan"
                            and not (resume_fdir / "plan.md").exists()
                            and read_json(resume_fdir / "blocker.json") is None
                            and self._read_intake_questions(resume_fdir)[0] is None
                        ):
                            meta = dict(lane.pipeline_meta or {})
                            meta["startup_intake_pending"] = True
                            meta["startup_blocked_panes"] = list(startup_blocked)
                            meta["startup_recovery_attempts"] = 0
                            meta.pop("startup_recovery_last_at", None)
                            resume_updates["pipeline_meta"] = meta
                    else:
                        cleaned_meta, meta_changed = _clear_startup_pending_meta(lane.pipeline_meta)
                        if isinstance(cleaned_meta, dict) and "hold" in cleaned_meta:
                            cleaned_meta = dict(cleaned_meta)
                            cleaned_meta.pop("hold", None)
                            meta_changed = True
                        if meta_changed:
                            resume_updates["pipeline_meta"] = cleaned_meta
                        if lane.failure_category == "startup_blocked":
                            resume_updates["failure_category"] = None
                        resume_updates["ceo_wake_pending"] = 0
                        resume_updates["ceo_wake_retries"] = 0
                    lane = self.ledger.update_lane(lane.lane_id, **resume_updates)
                    if not startup_blocked:
                        self._drop_ceo_inbox_lane(lane.lane_id)
                    reopened = True
            elif all_alive and not self.dry_run and self.herdr.is_inside_herdr():
                bootstrap_pending_names = []
                for role_key, pid in (
                    ("orch", lane.orch_pane),
                    ("brain", lane.brain_pane),
                    ("build", lane.build_pane),
                ):
                    if not pid:
                        continue
                    exp_model = self._expected_pane_model(lane, role_key)
                    st = self._pane_agy_bootstrap_status(pid, expected_model=exp_model)
                    if st.get("log_readable") and not st.get("ready"):
                        max_rotations = self._env_int(
                            "FACTORY_RESUME_BOOTSTRAP_MAX_ROTATIONS",
                            RESUME_BOOTSTRAP_MAX_ROTATIONS,
                            minimum=1,
                        )
                        retry_delay_s = self._env_float(
                            "FACTORY_RESUME_BOOTSTRAP_RETRY_DELAY_SECONDS",
                            RESUME_BOOTSTRAP_RETRY_DELAY_SECONDS,
                            minimum=0.0,
                        )
                        cur_pid = pid
                        cur_st = st
                        last_unhealthy_st = st
                        new_pid: str | None = None
                        new_ready = False
                        rotated_ok = False
                        attempts = 0
                        for attempt_idx in range(max_rotations):
                            if attempt_idx > 0 and retry_delay_s > 0.0:
                                time.sleep(retry_delay_s)
                            attempts += 1
                            lane, rotated_ok = self._rotate_pane(
                                lane,
                                role_key,
                                allow_bootstrap_incomplete=True,
                            )
                            new_pid = (
                                lane.build_pane
                                if role_key == "build"
                                else (lane.brain_pane if role_key == "brain" else lane.orch_pane)
                            )
                            self.ledger.record_event(
                                "resume_unhealthy_pane_rotated",
                                {
                                    "role": role_key,
                                    "old_pane": cur_pid,
                                    "new_pane": new_pid,
                                    "attempt": attempts,
                                    "rotated_ok": rotated_ok,
                                    "expected_model": exp_model,
                                    "propagated_model_label": cur_st.get("propagated_model_label"),
                                    "model_mismatch": bool(cur_st.get("model_mismatch")),
                                    "model_permanently_failed": bool(cur_st.get("model_permanently_failed")),
                                    "auto_mode": cur_st.get("auto_mode"),
                                },
                                lane_id=lane.lane_id,
                            )
                            if not rotated_ok:
                                new_ready = False
                                break
                            if not new_pid:
                                new_ready = True
                                break
                            new_st = self._pane_agy_bootstrap_status(new_pid, expected_model=exp_model)
                            new_ready = bool(new_st.get("ready")) and self._is_pane_agy_bootstrap_ready(
                                new_pid, expected_model=exp_model
                            )
                            if new_ready:
                                break
                            if not new_st.get("ready"):
                                cur_st = new_st
                                last_unhealthy_st = new_st
                                cur_pid = new_pid
                            if not (
                                new_st.get("model_permanently_failed") or new_st.get("model_mismatch")
                            ):
                                break
                        if not new_ready:
                            bootstrap_pending_names.append(_agent_name(role_key, lane.lane_id))
                        self._record_agy_startup_error(
                            lane,
                            role=role_key,
                            pane_id=pid,
                            error_kind=self._classify_bootstrap_error_kind(last_unhealthy_st),
                            status_dict=last_unhealthy_st,
                            expected_model=exp_model,
                            recovered=bool(new_ready),
                            attempts=attempts,
                            meta={"source": "resume", "new_pane": new_pid or ""},
                        )
                if bootstrap_pending_names and lane.stage == "plan" and not (wt_path / FACTORY_DIR_NAME / "plan.md").exists():
                    startup_blocked = list(bootstrap_pending_names)
                    meta = dict(lane.pipeline_meta or {})
                    meta["startup_intake_pending"] = True
                    meta["startup_bootstrap_pending"] = True
                    meta["startup_blocked_panes"] = list(bootstrap_pending_names)
                    msg = (
                        f"Rotated unhydrated AGY pane(s) {', '.join(bootstrap_pending_names)}; "
                        "waiting for model/experiment bootstrap"
                    )[:240]
                    lane = self.ledger.update_lane(
                        lane.lane_id,
                        status="RUN" if lane.status not in ("DONE", "CLEANED") else lane.status,
                        blocker_summary=msg,
                        failure_category=None,
                        pipeline_meta=meta,
                    )

            task_path = wt_path / FACTORY_DIR_NAME / "task.json"
            if clean_note and task_path.is_file():
                existing_task = read_json(task_path)
                if isinstance(existing_task, dict):
                    existing_task = dict(existing_task)
                    existing_task["body"] = merge_body_with_user_note(str(existing_task.get("body") or ""), clean_note)
                    existing_task["user_note"] = clean_note
                    write_json(task_path, existing_task)
            nudge_target, nudge_text = self._resume_nudge(lane)
            if clean_note and nudge_text:
                nudge_text = f"{nudge_text} (updated {task_path} user_note)"
            if not startup_blocked and nudge_target and lane.status not in ("DONE", "CLEANED"):
                clear_updates: dict[str, Any] = {}
                if lane.status in ("NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE", "WAIT_WIKI_LOCK", "AWAIT_INTAKE", "HELD"):
                    clear_updates["status"] = "RUN"
                    clear_updates["blocker_summary"] = None
                    clear_updates["ceo_wake_pending"] = 0
                    clear_updates["ceo_wake_retries"] = 0
                    self._drop_ceo_inbox_lane(lane.lane_id)
                cleaned_meta, meta_changed = _clear_startup_pending_meta(lane.pipeline_meta)
                if isinstance(cleaned_meta, dict) and "hold" in cleaned_meta:
                    cleaned_meta = dict(cleaned_meta)
                    cleaned_meta.pop("hold", None)
                    meta_changed = True
                if meta_changed:
                    clear_updates["pipeline_meta"] = cleaned_meta
                if lane.failure_category == "startup_blocked":
                    clear_updates["failure_category"] = None
                if clear_updates:
                    lane = self.ledger.update_lane(lane.lane_id, **clear_updates)
                    self._lane_idle_since.pop(lane.lane_id, None)
                    self._lane_watchdog_extensions.pop(lane.lane_id, None)
                target_handle = _lane_prompt_target(lane, nudge_target)
                self.herdr.agent_prompt(target_handle, nudge_text, wait=False)
            if not startup_blocked:
                if not bootstrap_pending_names:
                    self._resolve_agy_startup_errors(lane.lane_id, resolved_by="lane_resumed")
                (wt_path / FACTORY_DIR_NAME / "intake_questions.json").unlink(missing_ok=True)
                self._clear_intake_tracking(lane.lane_id)
                self._resolve_lane_alerts(lane.lane_id, resolved_by="lane_resumed")
                try:
                    self._publish_sidebar_stats()
                except Exception:
                    pass
            self.ledger.record_event(
                "lane_resumed",
                {"reopened": reopened, "nudge_target": nudge_target, "startup_blocked": startup_blocked},
                lane_id=lane.lane_id,
            )
            self.ensure_watch_running_best_effort()
            return {"action": "resumed_lane", "reopened": reopened, "startup_blocked": startup_blocked, "lane": lane.to_dict()}

        if repo_path is None:
            raise RuntimeError(f"No factory lane found for '{target}', and no git repository was specified.")
        policy = resolve_repo_policy(repo_path)
        repo_root = Path(policy.repo_root)
        existing_wt = _find_existing_worktree(repo_root, target)
        if existing_wt is not None:
            wt_path, branch = existing_wt
            if self.ledger.active_lane_count() >= self.max_lanes:
                raise RuntimeError(
                    f"Concurrency cap reached ({self.max_lanes} active lanes). Drain or finish a lane first."
                )
            beads = _read_beads_issue(repo_root, target)
            title = str(beads.get("title") or target)
            body = merge_body_with_user_note(str(beads.get("description") or ""), clean_note)
            delivery_mode = effective_delivery_mode(policy, requested_mode)
            base_sha = _git_output(repo_root, "rev-parse", "HEAD")
            lane_count = int(lanes_opt) if lanes_opt in ("2", "3") else 2
            builder_model = MODEL_BUILDER_DEFAULT
            lane_id, _ = self._allocate_lane_id(_make_lane_id(policy.repo_name, target))
            fdir = factory_dir(wt_path)
            adopt_task_path = fdir / "task.json"
            if not adopt_task_path.exists():
                adopt_payload: dict[str, Any] = {
                    "lane_id": lane_id,
                    "issue_id": target,
                    "title": title,
                    "body": body,
                    "repo_root": str(repo_root),
                    "repo_name": policy.repo_name,
                    "worktree_path": str(wt_path),
                    "branch": branch,
                    "base_branch": policy.default_branch,
                    "base_sha": base_sha,
                    "delivery_mode": delivery_mode,
                    "repo_policy": policy.to_dict(),
                    "lanes": lane_count,
                    "initial_builder_model": builder_model,
                    "builder_model": builder_model,
                    "builder_effort": model_effort_for(builder_model, default="high"),
                    "budgets": {
                        "max_repairs_per_finding": MAX_REPAIRS_PER_FINDING,
                        "max_total_rounds": MAX_TOTAL_ROUNDS,
                        "rotate_after_round": ROTATE_AFTER_ROUND,
                    },
                }
                if clean_note:
                    adopt_payload["user_note"] = clean_note
                write_json(adopt_task_path, adopt_payload)
            elif clean_note:
                existing_adopt_task = read_json(adopt_task_path)
                if isinstance(existing_adopt_task, dict):
                    existing_adopt_task = dict(existing_adopt_task)
                    existing_adopt_task["body"] = merge_body_with_user_note(str(existing_adopt_task.get("body") or ""), clean_note)
                    existing_adopt_task["user_note"] = clean_note
                    write_json(adopt_task_path, existing_adopt_task)
            ws_id: str | None = None
            orch_p = brain_p = build_p = None
            startup_blocked = []
            if self.dry_run or self.herdr.is_inside_herdr():
                wt_res = self.herdr.worktree_open(
                    cwd=str(repo_root),
                    path=str(wt_path),
                    label=lane_id,
                    focus=focus,
                )
                ws_id = _extract_workspace_id(wt_res)
                root_pane = _extract_pane_id(wt_res)
                if root_pane:
                    orch_p, brain_p, build_p, startup_blocked = self._start_lane_panes(
                        lane_id=lane_id,
                        wt_path=wt_path,
                        root_pane=root_pane,
                        lane_count=lane_count,
                        builder_model=builder_model,
                        builder_effort=model_effort_for(builder_model, default="high"),
                        repo_name=policy.repo_name,
                        repo_root=repo_root,
                    )
            lane = self.ledger.create_lane(
                lane_id=lane_id,
                issue_id=target,
                repo_root=str(repo_root),
                repo_name=policy.repo_name,
                worktree_path=str(wt_path),
                branch=branch,
                base_branch=policy.default_branch,
                base_sha=base_sha,
                delivery_mode=delivery_mode,
                delivery_style=policy.delivery_style,
                lane_count=lane_count,
                builder_model=builder_model,
                workspace_id=ws_id,
                orch_pane=orch_p,
                brain_pane=brain_p,
                build_pane=build_p,
                pipeline_meta={"initial_builder_model": builder_model},
            )
            if startup_blocked:
                adopt_updates: dict[str, Any] = {
                    "status": "NEEDS_USER",
                    "blocker_summary": f"Startup prompt blocked {', '.join(startup_blocked)} in workspace {ws_id or lane_id}; approve in Herdr then run factory-ctl resume {lane_id}",
                    "failure_category": "startup_blocked",
                }
                if (
                    lane.stage == "plan"
                    and not (fdir / "plan.md").exists()
                    and read_json(fdir / "blocker.json") is None
                    and self._read_intake_questions(fdir)[0] is None
                ):
                    meta = dict(lane.pipeline_meta or {})
                    meta["startup_intake_pending"] = True
                    meta["startup_blocked_panes"] = list(startup_blocked)
                    meta["startup_recovery_attempts"] = 0
                    meta.pop("startup_recovery_last_at", None)
                    adopt_updates["pipeline_meta"] = meta
                lane = self.ledger.update_lane(lane_id, **adopt_updates)
            else:
                nudge_target, nudge_text = self._resume_nudge(lane)
                if clean_note and nudge_text:
                    nudge_text = f"{nudge_text} (updated {adopt_task_path} user_note)"
                if nudge_target:
                    self.herdr.agent_prompt(_lane_prompt_target(lane, nudge_target), nudge_text, wait=False)
            self.ledger.record_event("worktree_adopted", {"worktree": str(wt_path), "branch": branch, "startup_blocked": startup_blocked}, lane_id=lane_id)
            self.ledger.record_event(
                "stage_transition",
                {"from_stage": None, "to_stage": "plan", "status": lane.status, "reason": "adopt_worktree"},
                lane_id=lane_id,
            )
            return {"action": "adopted_worktree", "reopened": True, "startup_blocked": startup_blocked, "lane": lane.to_dict()}

        spawned = self.spawn(
            repo_root,
            target,
            user_note=clean_note,
            requested_mode=requested_mode,
            lanes_opt=lanes_opt,
            worktree_base_dir=worktree_base_dir,
            use_herdr_worktree=use_herdr_worktree,
            focus=focus,
        )
        return {"action": "spawned_for_resume", "reopened": True, "lane": spawned.to_dict()}

    @staticmethod
    def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
        raw = os.environ.get(name, "").strip()
        if raw:
            try:
                val = float(raw)
                if val >= minimum:
                    return val
            except ValueError:
                pass
        return default

    @staticmethod
    def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
        raw = os.environ.get(name, "").strip()
        if raw:
            try:
                val = int(raw)
                if val >= minimum:
                    return val
            except ValueError:
                pass
        return default

    def _pane_agent_status(self, pane_id: str | None, agent_name: str) -> str | None:
        try:
            agents = self.herdr.agent_list()
        except Exception:
            agents = []
        if isinstance(agents, list):
            by_name: str | None = None
            for ag in agents:
                if not isinstance(ag, dict):
                    continue
                st = str(ag.get("agent_status") or ag.get("status") or "").strip().lower() or None
                if pane_id and ag.get("pane_id") == pane_id:
                    return st
                if agent_name and ag.get("name") == agent_name and by_name is None:
                    by_name = st
            if by_name is not None:
                return by_name
        target = pane_id or agent_name
        if not target:
            return None
        try:
            info = self.herdr.agent_get(target)
        except Exception:
            return None
        if not isinstance(info, dict):
            return None
        return str(info.get("agent_status") or info.get("status") or "").strip().lower() or None

    def _wait_for_pane_ready(
        self,
        pane_id: str | None,
        agent_name: str,
        *,
        timeout_s: float | None = None,
        poll_interval_s: float | None = None,
    ) -> str | None:
        timeout = (
            self._env_float("FACTORY_ROTATE_READY_TIMEOUT_SECONDS", 15.0, minimum=0.0)
            if timeout_s is None
            else max(0.0, float(timeout_s))
        )
        poll = (
            self._env_float("FACTORY_ROTATE_READY_POLL_SECONDS", 0.5, minimum=0.0)
            if poll_interval_s is None
            else max(0.0, float(poll_interval_s))
        )
        deadline = time.monotonic() + timeout
        while True:
            st = self._pane_agent_status(pane_id, agent_name)
            if st in ("idle", "done", "blocked"):
                return st
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return st
            if poll > 0:
                time.sleep(min(poll, remaining))
            else:
                time.sleep(0)

    def _prompt_pane(
        self,
        lane: LaneRecord,
        *,
        role: str,
        prompt: str,
        wait_ready: bool = False,
        skip_bootstrap_check: bool = False,
    ) -> dict[str, Any]:
        orig_pane_id = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
        if not skip_bootstrap_check:
            lane, _ = self._ensure_pane_bootstrap_ready_for_prompt(lane, role)
        target = _agent_name(role, lane.lane_id)
        pane_id = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
        if pane_id and pane_id != orig_pane_id and not prompt.lstrip().startswith("Load "):
            prompt_file = "builder.md" if role == "build" else ("brain.md" if role == "brain" else "orchestrator.md")
            role_prompt_path = resolve_prompt_path(
                self.prompts_dir,
                prompt_file,
                prompt_variant=lane.prompt_variant,
            )
            prompt = f"Load {role_prompt_path}. {prompt}"
        if wait_ready:
            ready_status = self._wait_for_pane_ready(pane_id, target)
            if ready_status == "blocked":
                self.ledger.record_event(
                    "prompt_skipped_blocked",
                    {"role": role, "target": target, "pane_id": pane_id},
                    lane_id=lane.lane_id,
                )
                return {"started": False, "skipped": True, "reason": "blocked"}
        res = self.herdr.agent_prompt(target, prompt, wait=False)
        if not (isinstance(res, dict) and res.get("started") is False):
            return res if isinstance(res, dict) else {"ok": True}
        max_attempts = self._env_int("FACTORY_PROMPT_RETRY_ATTEMPTS", 3, minimum=1)
        delay_s = self._env_float("FACTORY_PROMPT_RETRY_DELAY_SECONDS", 1.5, minimum=0.0)
        for _ in range(1, max_attempts):
            if delay_s > 0:
                time.sleep(delay_s)
            st = self._pane_agent_status(pane_id, target)
            if st in ("working", "blocked"):
                return res
            if st is None:
                st = self._wait_for_pane_ready(pane_id, target)
                if st in ("working", "blocked"):
                    return res
            res = self.herdr.agent_prompt(target, prompt, wait=False)
            if not (isinstance(res, dict) and res.get("started") is False):
                return res if isinstance(res, dict) else {"ok": True}
        self.ledger.record_event(
            "prompt_not_started",
            {"role": role, "target": target, "pane_id": pane_id, "attempts": max_attempts},
            lane_id=lane.lane_id,
        )
        return res

    def _rotate_pane(
        self,
        lane: LaneRecord,
        role: str,
        *,
        allow_bootstrap_incomplete: bool = False,
        preserve_session: bool = False,
    ) -> tuple[LaneRecord, bool]:
        """Rotate an orch, build, or brain pane into a fresh Herdr pane + AGY session."""
        if role not in ("orch", "build", "brain"):
            return lane, False
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return lane, False
        old_pane = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
        if not old_pane:
            return lane, False
        resume_sid = self._resolve_lane_resume_session(lane, role, pane_id=old_pane) if preserve_session else None
        direction = "down" if (lane.lane_count == 3 and role == "build") else "right"
        wt_path = Path(lane.worktree_path)
        try:
            split = self.herdr.pane_split(old_pane, direction=direction, cwd=str(wt_path), focus=False)
            new_pane = _extract_pane_id(split)
            if not new_pane:
                return lane, False
            try:
                self.herdr.pane_close(old_pane)
            except Exception:
                pass
            lane_settings = self._write_lane_settings(wt_path, repo_name=lane.repo_name, repo_root=lane.repo_root)
            add_dir_args = _lane_add_dir_args(lane.repo_root)
            if role == "build":
                effort = model_effort_for(lane.builder_model, default="medium")
                args = _build_agy_pane_args(
                    model=lane.builder_model,
                    effort=effort,
                    settings_path=lane_settings,
                    add_dir_args=add_dir_args,
                    log_file=self._agy_pane_log_path(_agent_name(role, lane.lane_id)),
                )
            elif role == "orch":
                args = _build_agy_pane_args(
                    model=MODEL_ORCHESTRATOR,
                    effort=model_effort_for(MODEL_ORCHESTRATOR, default="xhigh"),
                    settings_path=lane_settings,
                    add_dir_args=add_dir_args,
                    log_file=self._agy_pane_log_path(_agent_name(role, lane.lane_id)),
                )
            else:
                lane_brain_model = self._lane_brain_model(lane)
                args = _build_agy_pane_args(
                    model=lane_brain_model,
                    effort=model_effort_for(lane_brain_model, default="high"),
                    settings_path=lane_settings,
                    add_dir_args=add_dir_args,
                    log_file=self._agy_pane_log_path(_agent_name(role, lane.lane_id)),
                )
            resumed_session: str | None = None
            if resume_sid:
                args = build_agy_resume_args(args, resume_sid, agy_home=self._agy_home())
                if "--resume" in args:
                    resumed_session = resume_sid
            bootstrap_incomplete = False
            try:
                self.herdr.agent_start(_agent_name(role, lane.lane_id), kind="agy", pane_id=new_pane, args=args)
            except HerdrError as exc:
                if allow_bootstrap_incomplete and "agy bootstrap incomplete" in f"{exc} {exc.stderr}".lower():
                    bootstrap_incomplete = True
                else:
                    raise
            if not bootstrap_incomplete:
                self._wait_for_pane_ready(new_pane, _agent_name(role, lane.lane_id))
            self.ledger.finish_open_agent_tasks(lane.lane_id, role=role, status="rotated", outcome="pane_rotated")
            field = "build_pane" if role == "build" else ("brain_pane" if role == "brain" else "orch_pane")
            lane = self.ledger.update_lane(lane.lane_id, **{field: new_pane})
            self.ledger.record_event(
                "pane_rotated",
                {
                    "role": role,
                    "old_pane": old_pane,
                    "new_pane": new_pane,
                    "repair_rounds": lane.repair_rounds,
                    **({"resumed_session": resumed_session} if resumed_session else {}),
                    **({"bootstrap_incomplete": True} if bootstrap_incomplete else {}),
                },
                lane_id=lane.lane_id,
            )
            return lane, True
        except Exception:
            return lane, False

    @staticmethod
    def _ceo_packet_priority(packet: Mapping[str, Any]) -> int:
        ev = str(packet.get("event") or "").strip().upper()
        if ev == "HUMAN_DECISION":
            return -1
        if ev == "BLOCKED":
            return 0
        if ev == "CONFLICT":
            return 1
        if ev == "STALE":
            return 2
        if ev == "DONE":
            return 3
        return 2

    def _enqueue_ceo_packet(
        self,
        packet: Mapping[str, Any],
        *,
        lane_id: str = "",
        machine: str = "",
        wake_key: str = "",
        is_fleet: bool = False,
    ) -> str:
        raw_lid = lane_id or str(packet.get("lane_id") or "")
        key = qualify_machine_key(machine, raw_lid) if (machine and raw_lid) else (raw_lid or wake_key or str(time.time()))
        existing = self._ceo_inbox.get(key)
        queued_at = float(existing["queued_at"]) if (existing and existing.get("wake_key") == wake_key) else time.time()
        self._ceo_inbox[key] = {
            "key": key,
            "lane_id": raw_lid,
            "machine": machine,
            "wake_key": wake_key,
            "is_fleet": is_fleet,
            "priority": self._ceo_packet_priority(packet),
            "queued_at": queued_at,
            "packet": dict(packet),
        }
        return key

    def _drop_ceo_inbox_lane(self, lane_id: str, *, machine: str = "") -> None:
        if not self._ceo_inbox:
            return
        key = qualify_machine_key(machine, lane_id) if machine else lane_id
        self._ceo_inbox.pop(key, None)

    def _dispatch_or_queue_ceo_packet(
        self,
        packet: Mapping[str, Any],
        *,
        lane_id: str = "",
        machine: str = "",
        wake_key: str = "",
        is_fleet: bool = False,
        ceo_status: str | None = None,
    ) -> tuple[bool, str]:
        eff_status = ceo_status if ceo_status is not None else self._last_ceo_status
        if eff_status is None and self._last_collected_agents:
            for ag in self._last_collected_agents:
                if isinstance(ag, dict) and str(ag.get("name") or "").strip().lower() == "ceo":
                    st = str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
                    if st:
                        eff_status = st
                    break
        if not self.dry_run and (
            eff_status in ("working", "blocked")
            or (self._in_process_all and self._ceo_dispatched_this_tick)
        ):
            self._enqueue_ceo_packet(packet, lane_id=lane_id, machine=machine, wake_key=wake_key, is_fleet=is_fleet)
            return False, f"queued:{eff_status or 'busy_tick'}"
        text = json.dumps(dict(packet), ensure_ascii=False, sort_keys=True)
        try:
            self._prepare_ceo_prompt(source="dispatch_ceo_packet")
            res = self.herdr.agent_prompt("ceo", f"FACTORY_EVENT {text}", wait=False)
            if _prompt_result_not_started(res):
                self._enqueue_ceo_packet(packet, lane_id=lane_id, machine=machine, wake_key=wake_key, is_fleet=is_fleet)
                return False, "deferred:not_started"
            if self._in_process_all and not self.dry_run:
                self._ceo_dispatched_this_tick = True
            return True, "sent"
        except HerdrError as exc:
            self._enqueue_ceo_packet(packet, lane_id=lane_id, machine=machine, wake_key=wake_key, is_fleet=is_fleet)
            if "blocked" in f"{exc} {exc.stderr}".lower():
                self._handle_ceo_blocked_transition(None, True)
            return False, f"deferred:{exc}"

    def _singleton_live_status(self, role: str) -> str | None:
        norm = role.strip().lower()
        agents = self._last_collected_agents
        if not agents and not self.dry_run:
            try:
                agents = self.herdr.agent_list()
            except Exception:
                agents = []
        for ag in agents or ():
            if not isinstance(ag, dict):
                continue
            if str(ag.get("name") or "").strip().lower() == norm:
                st = str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
                return st or None
        return None

    def _enqueue_proactive_message(
        self,
        key: str,
        message: str,
        *,
        priority: int = 2,
        decision_id: str = "",
        lane_id: str = "",
        queued_at: float | None = None,
    ) -> None:
        existing = self._proactive_inbox.get(key)
        ts = float(queued_at) if queued_at is not None else (float(existing["queued_at"]) if existing else time.time())
        self._proactive_inbox[key] = {
            "key": key,
            "message": message,
            "priority": int(priority),
            "decision_id": decision_id,
            "lane_id": lane_id,
            "queued_at": ts,
        }

    def _dispatch_or_queue_proactive_message(
        self,
        message: str,
        *,
        key: str = "proactive_digest",
        priority: int = 2,
        decision_id: str = "",
        lane_id: str = "",
        fallback_to_ceo: bool = True,
    ) -> dict[str, Any]:
        status = self._singleton_live_status("proactive")
        if status in ("working", "blocked"):
            self._enqueue_proactive_message(
                key,
                message,
                priority=priority,
                decision_id=decision_id,
                lane_id=lane_id,
            )
            return {"delivered": False, "queued": True, "target": "proactive", "reason": f"proactive_{status}"}
        try:
            self.herdr.agent_prompt("proactive", message, wait=False)
            self._record_singleton_prompt("proactive")
            self._proactive_inbox.pop(key, None)
            if key == "proactive_digest":
                self.ledger.resolve_alerts(
                    all_open=True,
                    source="proactive_undelivered",
                    resolved_by="proactive_digest_delivered",
                )
            return {"delivered": True, "queued": False, "target": "proactive"}
        except Exception as exc:
            if status is not None or not fallback_to_ceo:
                self._enqueue_proactive_message(
                    key,
                    message,
                    priority=priority,
                    decision_id=decision_id,
                    lane_id=lane_id,
                )
                return {"delivered": False, "queued": True, "target": "proactive", "reason": str(exc)}
        try:
            ceo_st = self._singleton_live_status("ceo")
            if ceo_st in ("working", "blocked"):
                self._enqueue_proactive_message(
                    key,
                    message,
                    priority=priority,
                    decision_id=decision_id,
                    lane_id=lane_id,
                )
                return {"delivered": False, "queued": True, "target": "ceo", "reason": f"ceo_{ceo_st}"}
            self._prepare_ceo_prompt(source="proactive_fallback_ceo")
            self.herdr.agent_prompt("ceo", message, wait=False)
            return {"delivered": True, "queued": False, "target": "ceo"}
        except Exception:
            self._enqueue_proactive_message(
                key,
                message,
                priority=priority,
                decision_id=decision_id,
                lane_id=lane_id,
            )
            return {"delivered": False, "queued": True, "target": "none"}

    def _is_singleton_idle_despite_working(self, role: str, *, agent_kind: str | None = None) -> bool:
        norm_role = str(role or "").strip().lower()
        if (
            norm_role not in ("ceo", "proactive")
            or self.dry_run
            or getattr(self.herdr, "dry_run", False)
        ):
            return False
        norm_kind = str(agent_kind or "").strip().lower()
        if not norm_kind and self._last_collected_agents:
            for ag in self._last_collected_agents:
                if isinstance(ag, dict) and str(ag.get("name") or "").strip().lower() == norm_role:
                    norm_kind = str(
                        ag.get("agent_kind") or ag.get("kind") or ag.get("agent_type") or ag.get("agent") or ""
                    ).strip().lower()
                    break
        if norm_kind and norm_kind not in _AGY_AGENT_KINDS:
            return False
        try:
            recent = self.herdr.agent_read(norm_role, lines=30)
        except Exception:
            return False
        return is_agy_pane_idle_with_background_task(recent)

    def _flush_proactive_inbox(self, proactive_status: str | None) -> int:
        if not self._proactive_inbox or proactive_status == "blocked":
            return 0
        delivered_ids = self._delivered_human_decision_ids()
        for key in list(self._proactive_inbox.keys()):
            dec_id = str(self._proactive_inbox[key].get("decision_id") or "")
            if dec_id and dec_id in delivered_ids:
                self._proactive_inbox.pop(key, None)
        if not self._proactive_inbox:
            return 0
        working_idle_override = False
        if proactive_status == "working":
            has_decision = any(str(e.get("decision_id") or "") for e in self._proactive_inbox.values())
            if not has_decision or not self._is_singleton_idle_despite_working("proactive"):
                return 0
            working_idle_override = True
        candidates = (
            [e for e in self._proactive_inbox.values() if str(e.get("decision_id") or "")]
            if working_idle_override
            else list(self._proactive_inbox.values())
        )
        if not candidates:
            return 0
        ordered = sorted(
            candidates,
            key=lambda e: (int(e.get("priority", 2)), float(e.get("queued_at", 0.0))),
        )
        batch = ordered[:MAX_CEO_INBOX_BATCH]
        blob = "\n".join(str(item["message"]) for item in batch)
        try:
            res = self.herdr.agent_prompt("proactive", blob, wait=False)
            if _prompt_result_not_started(res):
                return 0
            self._record_singleton_prompt("proactive")
        except HerdrError:
            return 0
        flushed_digest = False
        for item in batch:
            self._proactive_inbox.pop(str(item["key"]), None)
            dec_id = str(item.get("decision_id") or "")
            if dec_id:
                ev_payload: dict[str, Any] = {
                    "decision_id": dec_id,
                    "via": "proactive_inbox",
                    "target_agent": "proactive",
                }
                if working_idle_override:
                    ev_payload["bg_task_override"] = True
                self.ledger.record_event(
                    "human_decision_delivered",
                    ev_payload,
                    lane_id=str(item.get("lane_id") or "") or None,
                )
            else:
                flushed_digest = True
        if flushed_digest:
            self.ledger.resolve_alerts(
                all_open=True,
                source="proactive_undelivered",
                resolved_by="proactive_inbox_delivered",
            )
        return len(batch)

    def _rehydrate_pending_ceo_wakes(self) -> None:
        now = time.time()
        retry_interval = self._ceo_wake_pending_retry_seconds()
        is_live_worker = (
            self.fleet_config.is_worker()
            and bool(self.fleet_config.master)
            and not self.dry_run
            and not getattr(self.herdr, "dry_run", False)
        )
        for lane in self.ledger.list_lanes(active_only=False):
            if not lane.ceo_wake_pending:
                continue
            progressed = lane.status in ("RUN", "CLEANED", "CANCELLED", "HELD", "NEEDS_USER")
            if not progressed and lane.status == "DONE" and not is_cleanup_hold(lane):
                fdir = Path(lane.worktree_path) / FACTORY_DIR_NAME
                if (fdir / "hq_approved.json").is_file() or self.ledger.list_events(lane_id=lane.lane_id, kind="hq_approved"):
                    progressed = True
            if progressed:
                self.ledger.update_lane(lane.lane_id, ceo_wake_pending=0)
                self._drop_ceo_inbox_lane(lane.lane_id)
                continue
            pkt = self._reconstruct_lane_ceo_packet(lane)
            if pkt is None:
                continue
            if is_live_worker:
                last_try = max(self._worker_pending_relay_ts.get(lane.lane_id, 0.0), float(lane.last_ceo_wake_at or 0.0))
                if (now - last_try) < retry_interval:
                    continue
                self._worker_pending_relay_ts[lane.lane_id] = now
                ok, detail = relay_ceo_packet_to_master(
                    str(self.fleet_config.master),
                    pkt,
                    host_name=self.fleet_config.resolved_host_name(),
                    hc_binary=self.herdr.hc_binary,
                )
                if ok:
                    self.ledger.update_lane(lane.lane_id, ceo_wake_pending=0, last_ceo_wake_at=now)
                    self.ledger.record_event(
                        "ceo_wake",
                        {
                            "wake_key": lane.last_ceo_wake_key or "",
                            "relayed_to_master": self.fleet_config.master,
                            "master_target": detail,
                            "via": "pending_retry",
                            "packet": pkt,
                        },
                        lane_id=lane.lane_id,
                    )
            elif lane.lane_id not in self._ceo_inbox:
                self._enqueue_ceo_packet(
                    pkt,
                    lane_id=lane.lane_id,
                    wake_key=lane.last_ceo_wake_key or "",
                )

    def _flush_ceo_inbox(self, ceo_status: str | None) -> int:
        if (
            not self._ceo_inbox
            or ceo_status == "blocked"
            or (self._in_process_all and self._ceo_dispatched_this_tick)
        ):
            return 0
        working_idle_override = False
        if ceo_status == "working":
            has_human_decision = any(
                str(e["packet"].get("event") or "").upper() == "HUMAN_DECISION"
                for e in self._ceo_inbox.values()
            )
            if not has_human_decision or not self._is_singleton_idle_despite_working("ceo"):
                return 0
            working_idle_override = True
        delivered_ids = self._delivered_human_decision_ids()
        for key in list(self._ceo_inbox.keys()):
            entry = self._ceo_inbox[key]
            if str(entry["packet"].get("event") or "").upper() == "HUMAN_DECISION":
                dec_id = str(entry["packet"].get("decision_id") or "")
                if dec_id and dec_id in delivered_ids:
                    self._ceo_inbox.pop(key, None)
                continue
            if working_idle_override:
                continue
            if not entry.get("machine") and entry.get("lane_id"):
                ln = self.ledger.get_lane(str(entry["lane_id"]))
                if ln is None or ln.status in ("RUN", "CLEANED", "CANCELLED", "HELD", "NEEDS_USER"):
                    if ln is not None and ln.ceo_wake_pending:
                        self.ledger.update_lane(ln.lane_id, ceo_wake_pending=0)
                    self._ceo_inbox.pop(key, None)
                    continue
                if ln.status == "DONE" and entry["packet"].get("event") == "DONE":
                    fdir = Path(ln.worktree_path) / FACTORY_DIR_NAME
                    if (fdir / "hq_approved.json").is_file() or self.ledger.list_events(lane_id=ln.lane_id, kind="hq_approved"):
                        if ln.ceo_wake_pending:
                            self.ledger.update_lane(ln.lane_id, ceo_wake_pending=0)
                        self._ceo_inbox.pop(key, None)
                        continue
        if not self._ceo_inbox:
            return 0
        candidates = (
            [
                e
                for e in self._ceo_inbox.values()
                if str(e["packet"].get("event") or "").upper() == "HUMAN_DECISION"
            ]
            if working_idle_override
            else list(self._ceo_inbox.values())
        )
        if not candidates:
            return 0
        ordered = sorted(
            candidates,
            key=lambda e: (int(e.get("priority", 2)), float(e.get("queued_at", 0.0))),
        )
        batch = ordered[:MAX_CEO_INBOX_BATCH]
        blob = "\n".join(
            f"FACTORY_EVENT {json.dumps(item['packet'], ensure_ascii=False, sort_keys=True)}"
            for item in batch
        )
        try:
            self._prepare_ceo_prompt(source="flush_ceo_inbox")
            res = self.herdr.agent_prompt("ceo", blob, wait=False)
            if _prompt_result_not_started(res):
                return 0
        except HerdrError as exc:
            if "blocked" in f"{exc} {exc.stderr}".lower():
                self._handle_ceo_blocked_transition(None, True)
            return 0
        if self._in_process_all and not self.dry_run:
            self._ceo_dispatched_this_tick = True
        now = time.time()
        for item in batch:
            self._ceo_inbox.pop(str(item["key"]), None)
            if str(item["packet"].get("event") or "").upper() == "HUMAN_DECISION":
                dec_id = str(item["packet"].get("decision_id") or "")
                if dec_id:
                    ev_payload: dict[str, Any] = {"decision_id": dec_id, "via": "ceo_inbox"}
                    if working_idle_override:
                        ev_payload["bg_task_override"] = True
                    self.ledger.record_event(
                        "human_decision_delivered",
                        ev_payload,
                        lane_id=str(item.get("lane_id") or "") or None,
                    )
            elif item.get("is_fleet") and item.get("wake_key") and item.get("machine"):
                self._record_fleet_ceo_wake(
                    str(item["wake_key"]),
                    machine=str(item["machine"]),
                    packet=item["packet"],
                )
            elif not item.get("machine") and item.get("lane_id"):
                lid = str(item["lane_id"])
                ln = self.ledger.get_lane(lid)
                retry_num = int(item["packet"].get("wake_retry") or 0)
                if ln is not None and (ln.ceo_wake_pending or retry_num > ln.ceo_wake_retries):
                    flush_updates: dict[str, Any] = {"ceo_wake_pending": 0, "last_ceo_wake_at": now}
                    if retry_num > ln.ceo_wake_retries:
                        flush_updates["ceo_wake_retries"] = retry_num
                        flush_updates["ceo_wakes"] = ln.ceo_wakes + 1
                    self.ledger.update_lane(lid, **flush_updates)
                    ev_data: dict[str, Any] = {
                        "wake_key": str(item.get("wake_key") or ln.last_ceo_wake_key or ""),
                        "via": "ceo_inbox",
                    }
                    if retry_num > 0:
                        ev_data["wake_retry"] = retry_num
                    self.ledger.record_event("ceo_wake_delivered", ev_data, lane_id=lid)
        return len(batch)

    def _wake_ceo(self, lane: LaneRecord, wake_key: str, packet: dict[str, Any], *, notify_user: bool = False) -> bool:
        if lane.last_ceo_wake_key == wake_key:
            return False
        text = json.dumps(packet, ensure_ascii=False, sort_keys=True)
        relayed_master: str | None = None
        relay_detail = ""
        deferred_reason = ""
        if self.fleet_config.is_worker() and self.fleet_config.master:
            if self.dry_run or getattr(self.herdr, "dry_run", False):
                self._prepare_ceo_prompt(source="wake_ceo_worker_dry")
                self.herdr.agent_prompt("ceo", f"FACTORY_EVENT {text}", wait=False)
            else:
                ok, detail = relay_ceo_packet_to_master(
                    self.fleet_config.master,
                    packet,
                    host_name=self.fleet_config.resolved_host_name(),
                    hc_binary=self.herdr.hc_binary,
                )
                if ok:
                    relayed_master = self.fleet_config.master
                    relay_detail = detail
                else:
                    relay_detail = detail
                    deferred_reason = detail
                    if not detail.startswith("master ceo busy"):
                        notify_user = True
        else:
            delivered, detail = self._dispatch_or_queue_ceo_packet(
                packet,
                lane_id=lane.lane_id,
                wake_key=wake_key,
            )
            if not delivered:
                deferred_reason = detail
        updates: dict[str, Any] = {
            "ceo_wakes": lane.ceo_wakes + 1,
            "last_ceo_wake_key": wake_key,
            "last_ceo_wake_at": time.time(),
            "ceo_wake_retries": 0,
            "ceo_wake_pending": 1 if deferred_reason else 0,
        }
        if notify_user:
            blk_fields = extract_blocker_card_fields(packet.get("blocker"))
            pkt_fields = extract_blocker_card_fields(packet)
            local_fields = read_lane_blocker_fields(
                None if lane.machine else lane.worktree_path,
                fallback_summary=lane.blocker_summary,
                branch=lane.branch,
                base_sha=lane.base_sha,
            )
            fallback_refs = extract_blocker_card_fields(None, fallback_branch=lane.branch, fallback_sha=lane.base_sha)
            merged_fields = merge_blocker_card_fields(blk_fields, pkt_fields, local_fields, fallback_refs)
            extra_sections = () if lane.machine else _read_lane_extra_sections(lane.worktree_path)
            notify_body = (
                format_blocker_decision_card(
                    merged_fields,
                    fallback_summary=lane.blocker_summary,
                    extra_sections=extra_sections,
                )
                or str(packet.get("failure") or packet.get("summary") or wake_key)
            )
            open_alerts = self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
            has_non_intake_alert = any(
                a.source != "await_intake" and a.source not in LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES
                for a in open_alerts
            )
            if not has_non_intake_alert:
                self.ledger.open_alert(
                    f"Factory decision needed: {lane.lane_id}",
                    body=notify_body,
                    lane_id=lane.lane_id,
                    source="blocker",
                    sound="request",
                    issue_id=lane.issue_id,
                    repo=lane.repo_name,
                    repo_path=lane.repo_root,
                    machine=lane.machine or "",
                )
                self.herdr.notification_show(
                    f"Factory decision needed: {lane.lane_id}",
                    body=notify_body,
                    sound="request",
                )
                updates["human_escalations"] = lane.human_escalations + 1
        self.ledger.update_lane(lane.lane_id, **updates)
        ev_payload: dict[str, Any] = {"wake_key": wake_key, "notify_user": notify_user, "packet": packet}
        if relayed_master:
            ev_payload["relayed_to_master"] = relayed_master
            ev_payload["master_target"] = relay_detail
        elif relay_detail:
            ev_payload["relay_error"] = relay_detail
        if deferred_reason:
            ev_payload["deferred"] = True
            ev_payload["defer_reason"] = deferred_reason
        self.ledger.record_event("ceo_wake", ev_payload, lane_id=lane.lane_id)
        return True

    def _maybe_retry_stale_needs_ceo(self, lane: LaneRecord, *, ceo_status: str | None = None) -> LaneRecord:
        if lane.status != "NEEDS_CEO" or not lane.last_ceo_wake_key:
            return lane
        if lane.ceo_wake_pending:
            return lane
        open_alerts = self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
        if any(a.source != "await_intake" for a in open_alerts):
            return lane
        base_s = self._needs_ceo_retry_base_seconds()
        if base_s <= 0.0:
            return lane
        now = time.time()
        wake_ts = lane.last_ceo_wake_at
        if wake_ts is None:
            for ev in reversed(self.ledger.list_events(lane_id=lane.lane_id, kind="ceo_wake")):
                if isinstance(ev.payload, dict) and ev.payload.get("wake_key") == lane.last_ceo_wake_key:
                    wake_ts = float(ev.created_at or 0.0)
                    break
        if wake_ts is None:
            wake_ts = float(lane.updated_at or now)
        max_backoff_s = self._needs_ceo_retry_max_backoff_seconds()
        wait_s = min(max_backoff_s, base_s * (2 ** max(0, lane.ceo_wake_retries)))
        if (now - float(wake_ts)) < wait_s:
            return lane
        max_retries = self._needs_ceo_max_retries()
        if lane.ceo_wake_retries < max_retries:
            is_live_worker = (
                self.fleet_config.is_worker()
                and bool(self.fleet_config.master)
                and not self.dry_run
                and not getattr(self.herdr, "dry_run", False)
            )
            if not is_live_worker and not self.dry_run:
                if ceo_status in ("working", "blocked") or (self._in_process_all and self._ceo_dispatched_this_tick):
                    return lane
            pkt = self._reconstruct_lane_ceo_packet(lane)
            if pkt is None:
                return lane
            retry_pkt = dict(pkt)
            next_retry = lane.ceo_wake_retries + 1
            retry_pkt["wake_retry"] = next_retry
            retry_pkt["stale_needs_ceo_seconds"] = int(max(0.0, now - float(wake_ts)))
            if is_live_worker:
                retry_interval = self._ceo_wake_pending_retry_seconds()
                last_try = self._worker_stale_retry_ts.get(lane.lane_id, 0.0)
                if (now - last_try) < retry_interval:
                    return lane
                self._worker_stale_retry_ts[lane.lane_id] = now
                ok, detail = relay_ceo_packet_to_master(
                    str(self.fleet_config.master),
                    retry_pkt,
                    host_name=self.fleet_config.resolved_host_name(),
                    hc_binary=self.herdr.hc_binary,
                )
                if ok:
                    updated = self.ledger.update_lane(
                        lane.lane_id,
                        ceo_wakes=lane.ceo_wakes + 1,
                        ceo_wake_retries=next_retry,
                        last_ceo_wake_at=now,
                        ceo_wake_pending=0,
                    )
                    self.ledger.record_event(
                        "ceo_wake",
                        {
                            "wake_key": lane.last_ceo_wake_key,
                            "stale_retry": True,
                            "retry": next_retry,
                            "relayed_to_master": self.fleet_config.master,
                            "master_target": detail,
                            "packet": retry_pkt,
                        },
                        lane_id=lane.lane_id,
                    )
                    return updated
                if detail.startswith("master ceo busy"):
                    return lane
                updated = self.ledger.update_lane(
                    lane.lane_id,
                    ceo_wake_retries=next_retry,
                    last_ceo_wake_at=now,
                    ceo_wake_pending=0,
                )
                self.ledger.record_event(
                    "ceo_wake",
                    {
                        "wake_key": lane.last_ceo_wake_key,
                        "stale_retry": True,
                        "retry": next_retry,
                        "relay_error": detail,
                        "deferred": True,
                        "packet": retry_pkt,
                    },
                    lane_id=lane.lane_id,
                )
                return updated
            delivered, defer_detail = self._dispatch_or_queue_ceo_packet(
                retry_pkt,
                lane_id=lane.lane_id,
                wake_key=lane.last_ceo_wake_key,
                ceo_status=ceo_status,
            )
            if delivered:
                updated = self.ledger.update_lane(
                    lane.lane_id,
                    ceo_wakes=lane.ceo_wakes + 1,
                    ceo_wake_retries=next_retry,
                    last_ceo_wake_at=now,
                    ceo_wake_pending=0,
                )
                self.ledger.record_event(
                    "ceo_wake",
                    {
                        "wake_key": lane.last_ceo_wake_key,
                        "stale_retry": True,
                        "retry": next_retry,
                        "packet": retry_pkt,
                    },
                    lane_id=lane.lane_id,
                )
                return updated
            updated = self.ledger.update_lane(lane.lane_id, ceo_wake_pending=1)
            self.ledger.record_event(
                "ceo_wake",
                {
                    "wake_key": lane.last_ceo_wake_key,
                    "stale_retry": True,
                    "retry": next_retry,
                    "deferred": True,
                    "defer_reason": defer_detail,
                    "packet": retry_pkt,
                },
                lane_id=lane.lane_id,
            )
            return updated

        elapsed_s = int(max(0.0, now - float(wake_ts)))
        elapsed_m = max(1, elapsed_s // 60)
        wake_pkt: Mapping[str, Any] = {}
        wake_evs = self.ledger.list_events(lane_id=lane.lane_id, kind="ceo_wake", limit=1)
        if wake_evs and isinstance(wake_evs[-1].payload, Mapping):
            raw_wp = wake_evs[-1].payload.get("packet")
            if isinstance(raw_wp, Mapping):
                wake_pkt = raw_wp
        merged_fields = merge_blocker_card_fields(
            extract_blocker_card_fields(wake_pkt.get("blocker")),
            extract_blocker_card_fields(wake_pkt),
            read_lane_blocker_fields(
                None if lane.machine else lane.worktree_path,
                fallback_summary=lane.blocker_summary,
                branch=lane.branch,
                base_sha=lane.base_sha,
            ),
            extract_blocker_card_fields(None, fallback_branch=lane.branch, fallback_sha=lane.base_sha),
        )
        extra_sections = () if lane.machine else _read_lane_extra_sections(lane.worktree_path)
        artifact_ctx = format_blocker_decision_card(
            merged_fields,
            fallback_summary=lane.blocker_summary,
            extra_sections=extra_sections,
        )
        parts = [
            f"Lane {lane.lane_id} ({lane.stage}) stayed in NEEDS_CEO unhandled for {elapsed_m}m after {lane.ceo_wake_retries} CEO wake retries.",
        ]
        if artifact_ctx:
            parts.append(artifact_ctx)
        summary_body = "\n\n".join(parts)
        title = f"NEEDS_CEO unhandled: {lane.lane_id}"
        self.ledger.open_alert(
            title,
            body=summary_body,
            lane_id=lane.lane_id,
            source="blocker",
            sound="request",
            issue_id=lane.issue_id,
            repo=lane.repo_name,
            repo_path=lane.repo_root,
            machine=lane.machine or "",
            dedupe_key=f"needs_ceo_stale:{lane.lane_id}:{lane.last_ceo_wake_key}",
        )
        self.herdr.notification_show(title, body=summary_body, sound="request")
        updated = self.ledger.update_lane(
            lane.lane_id,
            status="NEEDS_USER",
            human_escalations=lane.human_escalations + 1,
            ceo_wake_pending=0,
        )
        self._drop_ceo_inbox_lane(lane.lane_id)
        self.ledger.record_event(
            "needs_ceo_escalated",
            {
                "lane_id": lane.lane_id,
                "stage": lane.stage,
                "wake_key": lane.last_ceo_wake_key,
                "retries": lane.ceo_wake_retries,
                "elapsed_seconds": elapsed_s,
            },
            lane_id=lane.lane_id,
        )
        return updated

    def process_lane(self, lane: LaneRecord, *, agent_statuses: dict[str, str] | None = None) -> LaneRecord:
        if lane.status == "HELD":
            return lane
        prev_status = lane.status
        updated = self._process_lane_inner(lane, agent_statuses=agent_statuses)
        if prev_status in ("NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE", "AWAIT_INTAKE") and updated.status in (
            "RUN",
            "DONE",
        ):
            self._resolve_lane_alerts(lane.lane_id, resolved_by="stage_progress")
            self._drop_ceo_inbox_lane(lane.lane_id)
            if updated.ceo_wake_pending or updated.ceo_wake_retries:
                updated = self.ledger.update_lane(lane.lane_id, ceo_wake_pending=0, ceo_wake_retries=0)
        return updated

    def _process_lane_inner(self, lane: LaneRecord, *, agent_statuses: dict[str, str] | None = None) -> LaneRecord:
        wt = Path(lane.worktree_path)
        fdir = wt / FACTORY_DIR_NAME
        if not fdir.exists():
            return lane

        statuses = agent_statuses or {}
        blocked_pane = any(
            statuses.get(pid) == "blocked"
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid
        )
        any_working_pane = any(
            statuses.get(pid) == "working"
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid
        )
        lane = self._resolve_lane_permission_blocks_if_unblocked(lane, statuses)
        blocker = read_json(fdir / "blocker.json")
        if (
            lane.stage == "plan"
            and not any_working_pane
            and (
                lane.status == "NEEDS_USER"
                or (lane.status == "NEEDS_CEO" and lane.ceo_wakes >= 1)
            )
        ):
            parked = self._maybe_park_prerequisite_plan_lane(lane, fdir=fdir, blocker=blocker)
            if parked is not None:
                return parked
        intake_pane = self._intake_pane_id(lane)
        intake_status = str(statuses.get(intake_pane) or "").strip().lower() if intake_pane else ""
        prev_intake_status = self._lane_last_intake_status.get(lane.lane_id)
        has_plan_md = (fdir / "plan.md").exists()
        intake_questions, intake_summary = self._read_intake_questions(fdir)

        if lane.stage == "plan" and not has_plan_md and intake_pane:
            if intake_status == "working":
                self._lane_intake_seen_working.add(lane.lane_id)
            if lane.orch_pane and lane.brain_pane and str(statuses.get(lane.brain_pane) or "").strip().lower() == "working":
                self._lane_plan_brain_seen_working.add(lane.lane_id)
            if intake_status:
                self._lane_last_intake_status[lane.lane_id] = intake_status

        if blocker is None and lane.stage == "plan" and not has_plan_md:
            if blocked_pane:
                perm_info = self._detect_permission_block_info(lane, statuses)
                if perm_info is not None:
                    self._lane_intake_idle_since.pop(lane.lane_id, None)
                    return self._enter_permission_blocked(
                        lane,
                        detail=str(perm_info.get("detail") or "Command permission approval required in lane pane"),
                        statuses=statuses,
                        perm_info=perm_info,
                    )
            model_err_lane = self._maybe_recover_startup_model_error_lane(
                lane,
                fdir=fdir,
                statuses=statuses,
                intake_pane=intake_pane,
                intake_status=intake_status,
                blocked_pane=blocked_pane,
                any_working_pane=any_working_pane,
            )
            if model_err_lane is not None:
                return model_err_lane
            elig_err_lane = self._maybe_recover_pane_eligibility_error(
                lane,
                fdir=fdir,
                statuses=statuses,
                any_working_pane=any_working_pane,
            )
            if elig_err_lane is not None:
                return elig_err_lane
            if blocked_pane:
                plan_genuine_block = self.dry_run
                if not self.dry_run:
                    for _pid in (lane.orch_pane, lane.brain_pane, lane.build_pane):
                        if not _pid or statuses.get(_pid) != "blocked":
                            continue
                        _kind = self._pane_blocked_details.get(_pid, (None, None))[0]
                        try:
                            _recent = self.herdr.agent_read(_pid, lines=40)
                        except Exception:
                            _recent = ""
                        if _is_genuine_pane_block(_kind, _recent):
                            plan_genuine_block = True
                            break
                if plan_genuine_block:
                    self._lane_intake_idle_since.pop(lane.lane_id, None)
                    if lane.status == "NEEDS_USER" and self._is_startup_blocked_pending_intake(lane, fdir):
                        return lane
                    return self._enter_await_intake(lane, summary=intake_summary, statuses=statuses)
                blocked_pane = False
            recovered_lane = self._maybe_recover_startup_blocked_lane(
                lane,
                fdir=fdir,
                statuses=statuses,
                intake_pane=intake_pane,
                intake_status=intake_status,
                blocked_pane=blocked_pane,
                any_working_pane=any_working_pane,
            )
            if recovered_lane is not None:
                return recovered_lane
            if intake_questions is not None and intake_status != "working" and not any_working_pane:
                self._lane_intake_idle_since.pop(lane.lane_id, None)
                return self._enter_await_intake(lane, summary=intake_summary, statuses=statuses)
            if lane.status == "AWAIT_INTAKE" and not any_working_pane:
                return self._enter_await_intake(lane, summary=intake_summary, statuses=statuses)
            task_data = read_json(fdir / "task.json")
            raw_brief = task_data.get("clarified_brief") if isinstance(task_data, dict) else None
            has_clarified_brief = bool(raw_brief.strip()) if isinstance(raw_brief, str) else bool(raw_brief)
            three_pane_handed_off = bool(lane.orch_pane) and (
                lane.lane_id in self._lane_plan_brain_seen_working or has_clarified_brief
            )
            if (
                intake_pane
                and intake_status in ("idle", "done")
                and not any_working_pane
                and lane.lane_id in self._lane_intake_seen_working
                and not three_pane_handed_off
            ):
                mono_now = time.monotonic()
                prev_idle = self._lane_intake_idle_since.get(lane.lane_id)
                if prev_idle is not None and prev_idle[0] == lane.updated_at:
                    idle_elapsed = max(0.0, mono_now - prev_idle[1])
                else:
                    self._lane_intake_idle_since[lane.lane_id] = (lane.updated_at, mono_now)
                    idle_elapsed = 0.0
                if idle_elapsed >= self._intake_idle_grace_seconds():
                    self._lane_intake_idle_since.pop(lane.lane_id, None)
                    return self._enter_await_intake(lane, summary=intake_summary, statuses=statuses)
            else:
                self._lane_intake_idle_since.pop(lane.lane_id, None)
        if lane.stage in ("implement", "review", "deliver", "closeout") and blocker is None:
            stage_model_err_lane = self._maybe_recover_stage_pane_model_error(
                lane,
                fdir=fdir,
                statuses=statuses,
                any_working_pane=any_working_pane,
            )
            if stage_model_err_lane is not None:
                return stage_model_err_lane
            stage_elig_err_lane = self._maybe_recover_pane_eligibility_error(
                lane,
                fdir=fdir,
                statuses=statuses,
                any_working_pane=any_working_pane,
            )
            if stage_elig_err_lane is not None:
                return stage_elig_err_lane
        if blocker is not None or blocked_pane:
            if blocker is None and blocked_pane:
                perm_info = self._detect_permission_block_info(lane, statuses)
                if perm_info is not None:
                    return self._enter_permission_blocked(
                        lane,
                        detail=str(perm_info.get("detail") or "Command permission approval required in lane pane"),
                        statuses=statuses,
                        perm_info=perm_info,
                    )
            blocked_roles: list[tuple[str, str]] = []
            for role_prefix, pid in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane)):
                if pid and statuses.get(pid) == "blocked":
                    blocked_roles.append((role_prefix, pid))
            blocked_role_names = [_agent_name(role_prefix, lane.lane_id) for role_prefix, _pid in blocked_roles]
            primary_blocked_pane = blocked_role_names[0] if blocked_role_names else (
                _agent_name("build", lane.lane_id) if lane.build_pane else _agent_name("brain", lane.lane_id)
            )
            primary_pid = blocked_roles[0][1] if blocked_roles else None
            pkt = blocker or {
                "goal": lane.issue_id,
                "stage": lane.stage,
                "failure": "herdr_pane_blocked",
                "needs_human": False,
            }
            recent = ""
            if primary_blocked_pane and not self.dry_run:
                try:
                    recent = self.herdr.agent_read(primary_blocked_pane, lines=40)
                except Exception:
                    recent = ""
            if blocker is None:
                kind = self._pane_blocked_details.get(primary_pid, (None, None))[0] if primary_pid else None
                if not _is_genuine_pane_block(kind, recent):
                    return lane
            blocked_excerpt = summarize_blocked_pane_output(recent, fallback="") if recent else ""
            failure_text = str(pkt.get("failure", "blocked"))
            if blocker is None and blocked_role_names:
                wake_key = f"block:{lane.stage}:{failure_text}:{primary_blocked_pane}:{_excerpt_hash(blocked_excerpt)}"
            else:
                wake_key = f"block:{lane.stage}:{failure_text}"
            if lane.status in ("NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE") and lane.last_ceo_wake_key == wake_key:
                return lane
            cooldown_key = (lane.lane_id, lane.stage, failure_text)
            cooldown_s = self._ceo_rewake_cooldown_seconds()
            if (
                blocker is None
                and lane.status in ("NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE")
                and cooldown_s > 0.0
                and cooldown_key in self._lane_rewake_cooldown
                and (time.monotonic() - self._lane_rewake_cooldown[cooldown_key]) < cooldown_s
            ):
                return lane
            gate3 = self.jev.gate3_escalation(
                lane_id=lane.lane_id,
                lanes=lane.lane_count,
                blocker=pkt,
                recent_output=recent,
                active_override=self._jev_gate_override(lane, "escalation"),
            )
            failure_cat = classify_failure_category(failure_text, stage=lane.stage, status=lane.status)
            target = str(gate3.decision["target"])
            notify = bool(gate3.decision.get("notify_user")) or bool(pkt.get("needs_human"))
            if notify:
                target = "user"
            if target == "orchestrator" and lane.orch_pane:
                self.ledger.finish_open_agent_tasks(lane.lane_id, status="blocked", outcome=failure_cat)
                self.herdr.agent_prompt(_agent_name("orch", lane.lane_id), f"{fdir / 'blocker.json'} resolve", wait=False)
                return self.ledger.update_lane(
                    lane.lane_id,
                    status="BLOCKED_LANE",
                    blocker_summary=failure_text,
                    failure_category=failure_cat,
                    last_ceo_wake_key=wake_key,
                )
            new_status = "NEEDS_USER" if notify else "NEEDS_CEO"
            self.ledger.finish_open_agent_tasks(lane.lane_id, status="blocked", outcome=failure_cat)
            lane = self.ledger.update_lane(
                lane.lane_id,
                status=new_status,
                blocker_summary=failure_text,
                failure_category=failure_cat,
            )
            self._collect_lane_tokens_best_effort(lane)
            wake_packet: dict[str, Any] = {
                "event": "BLOCKED",
                "lane_id": lane.lane_id,
                "stage": lane.stage,
                "blocker_path": str(fdir / "blocker.json"),
                "failure": pkt.get("failure", "blocked"),
                "recommended": pkt.get("recommended", ""),
                "needs_human": notify,
            }
            if blocked_role_names:
                wake_packet["blocked_pane"] = primary_blocked_pane
                wake_packet["blocked_panes"] = blocked_role_names
            if blocked_excerpt:
                wake_packet["blocked_summary"] = blocked_excerpt
            blocker_inline = self._compact_blocker_inline(blocker)
            if blocker_inline:
                wake_packet["blocker"] = blocker_inline
            deliv_fields = _read_delivery_blocker_fields(fdir) if fdir.is_dir() else {}
            blk_map = blocker if isinstance(blocker, Mapping) else {}
            pkt_branch = str(blk_map.get("branch") or deliv_fields.get("branch") or lane.branch or "").strip()
            if pkt_branch:
                wake_packet["branch"] = pkt_branch
            pkt_sha = _short_sha_if_hex40(
                blk_map.get("sha")
                or blk_map.get("head_sha")
                or blk_map.get("commit_sha")
                or deliv_fields.get("sha")
                or lane.base_sha
            )
            if pkt_sha:
                wake_packet["sha"] = pkt_sha
            pkt_pr_url = str(blk_map.get("pr_url") or deliv_fields.get("pr_url") or "").strip()
            if pkt_pr_url:
                wake_packet["pr_url"] = pkt_pr_url
            ci_fail_path = fdir / "ci_failure.json"
            if ci_fail_path.is_file():
                wake_packet["ci_failure_path"] = str(ci_fail_path)
                ci_doc = read_json(ci_fail_path) or {}
                if ci_doc.get("combined_summary"):
                    wake_packet["ci_failure_summary"] = str(ci_doc["combined_summary"])[:1200]
            self._lane_rewake_cooldown[cooldown_key] = time.monotonic()
            self._wake_ceo(
                lane,
                wake_key,
                wake_packet,
                notify_user=notify,
            )
            return self.ledger.get_lane(lane.lane_id) or lane

        if lane.status in ("NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE", "AWAIT_INTAKE") and any_working_pane:
            skip_intake_clear = (
                lane.stage == "plan"
                and not has_plan_md
                and intake_questions is not None
                and intake_status == "working"
                and prev_intake_status == "working"
            )
            skip_pr_review_clear = self._is_delivery_awaiting_pr_review(lane, fdir)
            if not skip_intake_clear and not skip_pr_review_clear:
                prev_wake = lane.last_ceo_wake_key or ""
                still_progress_stalled = False
                if prev_wake.startswith("progress_stall:"):
                    prog = resolve_lane_progress(wt, lane_id=lane.lane_id)
                    still_progress_stalled = prog is not None and prog.is_stalled()
                if not still_progress_stalled:
                    prev_status = lane.status
                    updates: dict[str, Any] = {
                        "status": "RUN",
                        "blocker_summary": None,
                        "ceo_wake_pending": 0,
                        "ceo_wake_retries": 0,
                    }
                    if prev_wake.startswith(("block:", "stale:", "progress_stall:", "cap:")):
                        updates["last_ceo_wake_key"] = None
                        updates["last_ceo_wake_at"] = None
                    self._drop_ceo_inbox_lane(lane.lane_id)
                    cleaned_meta, meta_changed = _clear_startup_pending_meta(lane.pipeline_meta)
                    if meta_changed:
                        updates["pipeline_meta"] = cleaned_meta
                    was_startup_blocked = lane.failure_category == "startup_blocked"
                    if lane.failure_category in ("startup_blocked", "permission_blocked"):
                        updates["failure_category"] = None
                    lane = self.ledger.update_lane(lane.lane_id, **updates)
                    if was_startup_blocked or meta_changed:
                        self._resolve_agy_startup_errors(lane.lane_id, resolved_by="blocker_cleared")
                    self._lane_idle_since.pop(lane.lane_id, None)
                    self._lane_watchdog_extensions.pop(lane.lane_id, None)
                    self._lane_progress_extensions.pop(lane.lane_id, None)
                    if prev_status == "AWAIT_INTAKE" or (prev_status == "NEEDS_USER" and intake_questions is not None):
                        (fdir / "intake_questions.json").unlink(missing_ok=True)
                        self._lane_intake_idle_since.pop(lane.lane_id, None)
                    self.ledger.record_event(
                        "blocker_cleared",
                        {
                            "previous_status": prev_status,
                            "stage": lane.stage,
                            "reason": "pane_working_without_blocker",
                        },
                        lane_id=lane.lane_id,
                    )
                    self._resolve_lane_alerts(lane.lane_id, resolved_by="blocker_cleared")

        if lane.stage == "plan" and has_plan_md:
            (fdir / "intake_questions.json").unlink(missing_ok=True)
            self._clear_stale_stage_progress(fdir)
            self._clear_intake_tracking(lane.lane_id)
            self.ledger.finish_open_agent_tasks(lane.lane_id, stage="plan", status="completed", outcome="plan_ready")
            plan_ready_updates: dict[str, Any] = {
                "stage": "implement",
                "status": "RUN",
                "blocker_summary": None,
            }
            cleaned_meta, meta_changed = _clear_startup_pending_meta(lane.pipeline_meta)
            if meta_changed:
                plan_ready_updates["pipeline_meta"] = cleaned_meta
            was_startup_blocked = lane.failure_category == "startup_blocked"
            if was_startup_blocked:
                plan_ready_updates["failure_category"] = None
            lane = self.ledger.update_lane(lane.lane_id, **plan_ready_updates)
            if was_startup_blocked or meta_changed:
                self._resolve_agy_startup_errors(lane.lane_id, resolved_by="plan_ready")
            self.ledger.record_event(
                "stage_transition",
                {"from_stage": "plan", "to_stage": "implement", "status": "RUN", "reason": "plan_ready"},
                lane_id=lane.lane_id,
            )
            if lane.build_pane:
                lane, _ = self._ensure_pane_bootstrap_ready_for_prompt(lane, "build", statuses=statuses)
            self.ledger.start_agent_task(
                lane_id=lane.lane_id,
                role="build",
                stage="implement",
                action="implement",
                attempt=lane.repair_rounds + 1,
                model=lane.builder_model,
                pane_id=lane.build_pane,
            )
            if lane.build_pane:
                builder_prompt = resolve_prompt_path(self.prompts_dir, "builder.md", prompt_variant=lane.prompt_variant)
                self.herdr.agent_prompt(
                    _agent_name("build", lane.lane_id),
                    f"Load {builder_prompt}. Read {fdir / 'plan.md'} implement",
                    wait=False,
                )
            return lane

        if lane.stage == "implement" and (fdir / "candidate.json").exists():
            if lane.build_pane and statuses.get(lane.build_pane) == "working":
                return lane
            cand_raw = read_json(fdir / "candidate.json") or {}
            checks = cand_raw.get("checks") if isinstance(cand_raw.get("checks"), list) else []
            lane, transitioned = self._submit_candidate_for_review(
                lane,
                fdir=fdir,
                wt=wt,
                checks=checks,
                from_stage="implement",
                allow_checks_only=True,
            )
            if transitioned:
                return lane

        if lane.stage == "review":
            if lane.brain_pane and statuses.get(lane.brain_pane) == "working":
                return lane
            if lane.build_pane and statuses.get(lane.build_pane) == "working":
                return lane
            cand_raw = read_json(fdir / "candidate.json") or {}
            cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
            last_sha = (lane.last_candidate_sha or "").strip().lower()
            verdict = parse_review(wt)
            if cand_sha and cand_sha != last_sha:
                checks = cand_raw.get("checks") if isinstance(cand_raw.get("checks"), list) else []
                already_passed = (
                    verdict is not None
                    and verdict.verdict == "PASS"
                    and (verdict.candidate_sha256 or "").strip().lower() == cand_sha
                )
                synced_pass = False
                if already_passed:
                    lane, _ = self._resolve_effective_base_sha(lane, fdir=fdir, wt=wt)
                    preflight = preflight_candidate(
                        wt,
                        expected_sha=cand_sha,
                        base_branch=lane.base_branch,
                        write_artifact=True,
                    )
                    if preflight.get("ready_for_review"):
                        effective_checks = checks or ((read_json(fdir / "checks.json") or {}).get("checks") or [])
                        if not isinstance(effective_checks, list):
                            effective_checks = []
                        checks_sha = str(cand_raw.get("checks_sha256") or "") or _checks_digest(effective_checks)
                        write_json(
                            fdir / "review_submission.json",
                            {
                                "candidate_sha256": cand_sha,
                                "prev_candidate_sha256": last_sha,
                                "checks_sha256": checks_sha,
                                "submitted_at": time.time(),
                            },
                        )
                        delivery_path = fdir / "delivery.json"
                        if delivery_path.is_file():
                            prev_delivery = read_json(delivery_path) or {}
                            if prev_delivery.get("status") != "delivered":
                                delivery_path.replace(fdir / "delivery.prev.json")
                        ci_failure_path = fdir / "ci_failure.json"
                        if ci_failure_path.is_file():
                            ci_failure_path.replace(fdir / "ci_failure.prev.json")
                        prev_status = lane.status
                        updates: dict[str, Any] = {
                            "last_candidate_sha": cand_sha,
                            "status": "RUN",
                            "blocker_summary": None,
                            "ceo_wake_pending": 0,
                            "ceo_wake_retries": 0,
                        }
                        if (lane.last_ceo_wake_key or "").startswith(("cap:", "block:")):
                            updates["last_ceo_wake_key"] = None
                            updates["last_ceo_wake_at"] = None
                        lane = self.ledger.update_lane(lane.lane_id, **updates)
                        self._drop_ceo_inbox_lane(lane.lane_id)
                        self._lane_idle_since.pop(lane.lane_id, None)
                        self._lane_watchdog_extensions.pop(lane.lane_id, None)
                        if prev_status in ("NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE"):
                            self._resolve_lane_alerts(lane.lane_id, resolved_by="blocker_cleared")
                        synced_pass = True
                if not synced_pass:
                    prev_status = lane.status
                    lane, transitioned = self._submit_candidate_for_review(
                        lane,
                        fdir=fdir,
                        wt=wt,
                        checks=checks,
                        from_stage="review",
                        allow_checks_only=False,
                    )
                    if transitioned:
                        if (lane.last_ceo_wake_key or "").startswith(("cap:", "block:")):
                            lane = self.ledger.update_lane(
                                lane.lane_id,
                                last_ceo_wake_key=None,
                                last_ceo_wake_at=None,
                                ceo_wake_pending=0,
                                ceo_wake_retries=0,
                            )
                        elif lane.ceo_wake_pending or lane.ceo_wake_retries:
                            lane = self.ledger.update_lane(
                                lane.lane_id,
                                ceo_wake_pending=0,
                                ceo_wake_retries=0,
                            )
                        self._drop_ceo_inbox_lane(lane.lane_id)
                        if prev_status in ("NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE"):
                            self._resolve_lane_alerts(lane.lane_id, resolved_by="blocker_cleared")
                        return lane
                    return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)
            if verdict is None:
                return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)
            if verdict.candidate_sha256 and lane.last_candidate_sha and verdict.candidate_sha256.lower() != lane.last_candidate_sha.lower():
                return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)
            if verdict.verdict == "PASS":
                first_pass = 1 if lane.repair_rounds == 0 else 0
                sub_doc = read_json(fdir / "review_submission.json") or {}
                code_fix, process_fix = _review_fix_flags(
                    sub_doc.get("prev_candidate_sha256"),
                    verdict.candidate_sha256 or lane.last_candidate_sha,
                )
                self.ledger.finish_open_agent_tasks(lane.lane_id, stage="review", status="completed", outcome="PASS")
                self.ledger.record_event(
                    "review_verdict",
                    {
                        "verdict": "PASS",
                        "candidate_sha256": verdict.candidate_sha256 or lane.last_candidate_sha,
                        "repair_rounds": lane.repair_rounds,
                        "finding_keys": list(verdict.finding_keys),
                        "first_pass_accept": bool(first_pass),
                        "code_fix": code_fix,
                        "process_fix": process_fix,
                    },
                    lane_id=lane.lane_id,
                )
                self._collect_lane_tokens_best_effort(lane)
                if lane.delivery_mode == "local-only":
                    lane = self.ledger.update_lane(
                        lane.lane_id,
                        stage="done",
                        status="DONE",
                        first_pass_accept=first_pass,
                        blocker_summary=None,
                        completed_at=time.time(),
                    )
                    self.ledger.record_event(
                        "stage_transition",
                        {"from_stage": "review", "to_stage": "done", "status": "DONE", "reason": "pass_local_only"},
                        lane_id=lane.lane_id,
                    )
                    self._resolve_lane_alerts(lane.lane_id, resolved_by="lane_done")
                    closeout_doc = read_json(fdir / "closeout.json")
                    honcho_check = assess_honcho_closeout(
                        closeout_doc if isinstance(closeout_doc, dict) else {},
                        delivery_mode=lane.delivery_mode,
                    )
                    honcho_failed = honcho_check["status"] == "failed" or (
                        self._require_honcho_enabled() and honcho_check["status"] == "missing"
                    )
                    if self._is_clean_auto_approvable_done(
                        lane,
                        delivery=None,
                        closeout=closeout_doc if isinstance(closeout_doc, dict) else None,
                        honcho_failed=honcho_failed,
                        wiki_enqueue_info={},
                        release_gate=None,
                    ):
                        self.approve_done(lane.lane_id, approved_by="auto_done")
                        return self.ledger.get_lane(lane.lane_id) or lane
                    safety = self._assess_local_only_worktree_safety(lane, wt=wt)
                    bead_closed = self._is_bead_closed(lane, fdir)
                    done_packet: dict[str, Any] = {
                        "event": "DONE",
                        "lane_id": lane.lane_id,
                        "issue_id": lane.issue_id,
                        "delivery_mode": lane.delivery_mode,
                        "candidate_sha256": lane.last_candidate_sha,
                        "repair_rounds": lane.repair_rounds,
                        "worktree_clean": bool(safety["safe"]),
                        "bead_closed": bead_closed,
                    }
                    if honcho_failed:
                        done_packet["honcho_error"] = honcho_check["reason"]
                    if not safety["safe"]:
                        done_packet["local_changes_reason"] = safety["reason"]
                        if safety["dirty_files"]:
                            done_packet["dirty_files"] = safety["dirty_files"][:10]
                    self._wake_ceo(lane, f"done:{lane.last_candidate_sha}", done_packet)
                    return self.ledger.get_lane(lane.lane_id) or lane
                self._clear_stale_stage_progress(fdir)
                lane = self.ledger.update_lane(
                    lane.lane_id,
                    stage="deliver",
                    status="RUN",
                    first_pass_accept=first_pass,
                    blocker_summary=None,
                )
                self.ledger.record_event(
                    "stage_transition",
                    {"from_stage": "review", "to_stage": "deliver", "status": "RUN", "reason": "review_pass"},
                    lane_id=lane.lane_id,
                )
                if lane.build_pane:
                    lane, _ = self._ensure_pane_bootstrap_ready_for_prompt(lane, "build", statuses=statuses)
                self.ledger.start_agent_task(
                    lane_id=lane.lane_id,
                    role="build",
                    stage="deliver",
                    action="deliver",
                    attempt=1,
                    model=lane.builder_model,
                    pane_id=lane.build_pane,
                )
                if lane.build_pane:
                    self.herdr.agent_prompt(_agent_name("build", lane.lane_id), f"{fdir / 'review.md'} deliver", wait=False)
                return lane

            if verdict.verdict == "FIX":
                finding_keys = verdict.finding_keys or ()
                keyed = bool(finding_keys)
                sub_doc = read_json(fdir / "review_submission.json") or {}
                code_fix, process_fix = _review_fix_flags(
                    sub_doc.get("prev_candidate_sha256"),
                    verdict.candidate_sha256 or lane.last_candidate_sha,
                )
                format_exhausted = False
                if not finding_keys:
                    fmt_path = fdir / "review.format_error.json"
                    prev_fmt = read_json(fmt_path) or {}
                    cur_cand_sha = str(verdict.candidate_sha256 or lane.last_candidate_sha or "")
                    format_retries = (
                        int(prev_fmt.get("format_retries") or 0)
                        if str(prev_fmt.get("candidate_sha256") or "") == cur_cand_sha
                        else 0
                    )
                    if format_retries < REVIEW_FORMAT_MAX_RETRIES:
                        write_json(
                            fmt_path,
                            {
                                "candidate_sha256": cur_cand_sha,
                                "format_retries": format_retries + 1,
                                "reason": "review.md lacks keyed [KEY-*] Required Defects",
                            },
                        )
                        self.ledger.finish_open_agent_tasks(
                            lane.lane_id, stage="review", status="completed", outcome="FIX_FORMAT_ERROR"
                        )
                        self.ledger.record_event(
                            "review_verdict",
                            {
                                "verdict": "FIX",
                                "candidate_sha256": verdict.candidate_sha256 or lane.last_candidate_sha,
                                "repair_rounds": lane.repair_rounds,
                                "finding_keys": [],
                                "format_error": True,
                                "format_retries": format_retries + 1,
                                "keyed": keyed,
                                "code_fix": code_fix,
                                "process_fix": process_fix,
                            },
                            lane_id=lane.lane_id,
                        )
                        self._collect_lane_tokens_best_effort(lane)
                        self.ledger.start_agent_task(
                            lane_id=lane.lane_id,
                            role="brain",
                            stage="review",
                            action="review_format_fix",
                            attempt=lane.repair_rounds + 1,
                            model=self._lane_brain_model(lane),
                            pane_id=lane.brain_pane,
                        )
                        if lane.brain_pane:
                            self.herdr.agent_prompt(
                                _agent_name("brain", lane.lane_id),
                                f"{fdir / 'review.md'} lacks keyed [KEY-*] Required Defects — re-emit review",
                                wait=False,
                            )
                        return lane
                    keys = ("KEY-GENERIC",)
                    format_exhausted = True
                else:
                    keys = finding_keys
                new_rounds = lane.repair_rounds + 1
                counts = dict(lane.finding_counts)
                for key in keys:
                    counts[key] = counts.get(key, 0) + 1
                over_finding = [
                    k for k, v in counts.items()
                    if k != "KEY-GENERIC" and v > MAX_REPAIRS_PER_FINDING
                ]
                cap_exceeded = bool(over_finding or new_rounds > MAX_TOTAL_ROUNDS)
                self.ledger.finish_open_agent_tasks(
                    lane.lane_id,
                    stage="review",
                    status="failed" if cap_exceeded else "completed",
                    outcome="FIX_CAP_EXCEEDED" if cap_exceeded else "FIX",
                )
                self.ledger.record_event(
                    "review_verdict",
                    {
                        "verdict": "FIX",
                        "candidate_sha256": verdict.candidate_sha256 or lane.last_candidate_sha,
                        "repair_rounds": new_rounds,
                        "finding_keys": list(keys),
                        "cap_exceeded": cap_exceeded,
                        "keyed": keyed,
                        "code_fix": code_fix,
                        "process_fix": process_fix,
                    },
                    lane_id=lane.lane_id,
                )
                self._collect_lane_tokens_best_effort(lane)
                if cap_exceeded:
                    pkt = {
                        "goal": lane.issue_id,
                        "stage": "review",
                        "failure": f"repair_cap_exceeded: rounds={new_rounds}, findings={over_finding}",
                        "options": ["CEO provide targeted fix direction", "Escalate to human"],
                        "recommended": "CEO inspect review.md and issue targeted directive",
                        "risk": "non-converging repair loop",
                        "needs_human": False,
                    }
                    write_json(fdir / "blocker.json", pkt)
                    lane = self.ledger.update_lane(
                        lane.lane_id,
                        repair_rounds=new_rounds,
                        finding_counts=counts,
                        status="NEEDS_CEO",
                        blocker_summary=pkt["failure"],
                        failure_category="repair_cap_exceeded",
                    )
                    self.ledger.record_event(
                        "lane_failed",
                        {
                            "stage": "review",
                            "status": "NEEDS_CEO",
                            "failure_category": "repair_cap_exceeded",
                            "failure": pkt["failure"],
                        },
                        lane_id=lane.lane_id,
                    )
                    self._wake_ceo(lane, f"cap:{new_rounds}:{lane.last_candidate_sha}", {"event": "BLOCKED", "lane_id": lane.lane_id, **pkt})
                    return self.ledger.get_lane(lane.lane_id) or lane

                lane = self.ledger.update_lane(
                    lane.lane_id,
                    stage="implement",
                    status="RUN",
                    repair_rounds=new_rounds,
                    finding_counts=counts,
                    blocker_summary=None,
                )
                self.ledger.record_event(
                    "stage_transition",
                    {
                        "from_stage": "review",
                        "to_stage": "implement",
                        "status": "RUN",
                        "repair_round": new_rounds,
                        "finding_keys": list(keys),
                        "reason": "review_fix",
                    },
                    lane_id=lane.lane_id,
                )
                lane, builder_upgraded, _brain_upgraded = self._maybe_upgrade_downgraded_models(
                    lane, fdir=fdir, repair_round=new_rounds
                )
                rotated_build = False
                if (new_rounds > ROTATE_AFTER_ROUND or builder_upgraded) and lane.build_pane:
                    lane, rotated_build = self._rotate_pane(lane, "build", allow_bootstrap_incomplete=True)
                self.ledger.start_agent_task(
                    lane_id=lane.lane_id,
                    role="build",
                    stage="implement",
                    action="repair",
                    attempt=new_rounds + 1,
                    model=lane.builder_model,
                    pane_id=lane.build_pane,
                )
                if lane.build_pane:
                    if rotated_build:
                        builder_prompt = resolve_prompt_path(self.prompts_dir, "builder.md", prompt_variant=lane.prompt_variant)
                        repair_prompt = f"Load {builder_prompt}. Read {_repair_nudge_files(fdir)} repair"
                    else:
                        rotate_note = " (fresh-findings-only)" if new_rounds > ROTATE_AFTER_ROUND else ""
                        repair_prompt = f"{_repair_nudge_files(fdir)} repair{rotate_note}"
                    self._prompt_pane(
                        lane,
                        role="build",
                        prompt=repair_prompt,
                        wait_ready=rotated_build,
                    )
                    lane = self.ledger.get_lane(lane.lane_id) or lane
                if format_exhausted:
                    self._wake_ceo(
                        lane,
                        f"review_format:{lane.last_candidate_sha}",
                        {
                            "event": "FORMAT_ERROR",
                            "lane_id": lane.lane_id,
                            "failure": "brain review repeatedly missing keyed [KEY-*] Required Defects",
                            "repair_rounds": new_rounds,
                            "needs_human": False,
                        },
                    )
                return lane

            if verdict.verdict == "BLOCKED":
                self.ledger.finish_open_agent_tasks(lane.lane_id, stage="review", status="failed", outcome="BLOCKED")
                self.ledger.record_event(
                    "review_verdict",
                    {
                        "verdict": "BLOCKED",
                        "candidate_sha256": verdict.candidate_sha256 or lane.last_candidate_sha,
                        "repair_rounds": lane.repair_rounds,
                        "finding_keys": list(verdict.finding_keys),
                    },
                    lane_id=lane.lane_id,
                )
                self.ledger.record_event(
                    "lane_failed",
                    {
                        "stage": "review",
                        "status": "NEEDS_CEO",
                        "failure_category": "review_blocked",
                        "failure": "brain_review_blocked",
                    },
                    lane_id=lane.lane_id,
                )
                self._collect_lane_tokens_best_effort(lane)
                pkt = {
                    "goal": lane.issue_id,
                    "stage": "review",
                    "failure": "brain_review_blocked",
                    "needs_human": False,
                }
                write_json(fdir / "blocker.json", pkt)
                return self.process_lane(lane, agent_statuses=statuses)

        if lane.stage == "deliver":
            delivery = read_json(fdir / "delivery.json")
            delivery_matches_candidate = bool(delivery) and (
                not delivery.get("candidate_sha256")
                or not lane.last_candidate_sha
                or str(delivery.get("candidate_sha256")) == str(lane.last_candidate_sha)
            )
            if delivery_matches_candidate and delivery.get("status") == "delivered":
                wiki_cfg = load_wiki_config()
                if wiki_cfg.mode == "direct":
                    acquired, holder = self.ledger.acquire_lock("wiki", lane.lane_id)
                    if not acquired:
                        info = self._inspect_wiki_lock()
                        if info and info["state"] in ("orphaned", "stale", "stale_external"):
                            summary = f"wiki lock {info['state']}: held by {holder}"
                        else:
                            summary = f"wiki lock held by {holder}"
                        if (
                            lane.status != "WAIT_WIKI_LOCK"
                            or lane.blocker_summary != summary
                            or lane.failure_category != "wiki_lock_timeout"
                        ):
                            lane = self.ledger.update_lane(
                                lane.lane_id,
                                status="WAIT_WIKI_LOCK",
                                blocker_summary=summary,
                                failure_category="wiki_lock_timeout",
                            )
                        if info and info["state"] in ("orphaned", "stale", "stale_external"):
                            wake_key = f"wiki_lock:{holder}:{int(info['acquired_at'])}:{info['state']}"
                            packet = {
                                "event": "CONFLICT",
                                "reason": f"wiki_lock_{info['state']}",
                                "lane_id": lane.lane_id,
                                "stage": "deliver",
                                "holder": holder,
                                "lock_state": info["state"],
                                "lock_age_seconds": int(info["age_seconds"]),
                                "failure": info["reason"],
                                "recommended": (
                                    f"Run factory-ctl wiki-lock status; if {holder} is no longer active, "
                                    f"run factory-ctl wiki-lock release --lane {holder}"
                                ),
                                "needs_human": False,
                            }
                            self._wake_ceo(lane, wake_key, packet, notify_user=False)
                        return self.ledger.get_lane(lane.lane_id) or lane
                self.ledger.finish_open_agent_tasks(lane.lane_id, stage="deliver", status="completed", outcome="delivered")
                if lane.delivery_mode == "deliver":
                    merged_sha = str(delivery.get("merge_commit_sha") or delivery.get("commit_sha") or "").strip()
                    if merged_sha:
                        try:
                            rel = self.releases.track_release(
                                lane.repo_root,
                                merged_sha,
                                lane_id=lane.lane_id,
                                issue_id=lane.issue_id,
                                pr_number=int(delivery["pr_number"]) if delivery.get("pr_number") else None,
                                pr_url=str(delivery.get("pr_url") or "") or None,
                            )
                            if rel is not None and rel.stages:
                                self._ensure_deployments_visible_for_release()
                        except Exception as exc:
                            self.ledger.record_event(
                                "release_track_failed",
                                {
                                    "repo_name": lane.repo_name,
                                    "commit_sha": merged_sha,
                                    "error": str(exc)[:300],
                                },
                                lane_id=lane.lane_id,
                            )
                self._clear_stale_stage_progress(fdir)
                lane = self.ledger.update_lane(lane.lane_id, stage="closeout", status="RUN", blocker_summary=None)
                self.ledger.record_event(
                    "stage_transition",
                    {"from_stage": "deliver", "to_stage": "closeout", "status": "RUN", "reason": "delivered"},
                    lane_id=lane.lane_id,
                )
                if lane.brain_pane:
                    lane, _ = self._ensure_pane_bootstrap_ready_for_prompt(lane, "brain", statuses=statuses)
                self.ledger.start_agent_task(
                    lane_id=lane.lane_id,
                    role="brain",
                    stage="closeout",
                    action="closeout",
                    attempt=1,
                    model=self._lane_brain_model(lane),
                    pane_id=lane.brain_pane,
                )
                if lane.brain_pane:
                    self.herdr.agent_prompt(_agent_name("brain", lane.lane_id), f"{fdir / 'delivery.json'} closeout", wait=False)
                return lane

            if (fdir / "candidate.json").exists() and not (
                lane.build_pane and statuses.get(lane.build_pane) == "working"
            ):
                cand_raw = read_json(fdir / "candidate.json") or {}
                cand_sha = str(cand_raw.get("candidate_sha256") or "").lower()
                if cand_sha and cand_sha != str(lane.last_candidate_sha or "").lower():
                    verdict = parse_review(wt)
                    already_passed = bool(
                        verdict is not None
                        and verdict.verdict == "PASS"
                        and verdict.candidate_sha256 == cand_sha
                    )
                    if not already_passed:
                        checks = cand_raw.get("checks") if isinstance(cand_raw.get("checks"), list) else []
                        lane, transitioned = self._submit_candidate_for_review(
                            lane,
                            fdir=fdir,
                            wt=wt,
                            checks=checks,
                            from_stage="deliver",
                            allow_checks_only=False,
                        )
                        if transitioned:
                            return lane

            if delivery_matches_candidate:
                d_status = str(delivery.get("status") or "")
                pr_num = delivery.get("pr_number")
                ci_state = str(delivery.get("ci_state") or "pending")
                if d_status == "pr_open" and pr_num:
                    summary = f"PR #{pr_num} CI {ci_state}"
                    if lane.blocker_summary != summary:
                        lane = self.ledger.update_lane(lane.lane_id, blocker_summary=summary)
                elif d_status == "pr_ci_passed":
                    pr_url = str(delivery.get("pr_url") or "").strip()
                    pr_branch = str(
                        delivery.get("source_branch")
                        or delivery.get("branch")
                        or lane.branch
                        or ""
                    ).strip()
                    head_sha = str(
                        delivery.get("source_sha")
                        or delivery.get("commit_sha")
                        or lane.last_candidate_sha
                        or ""
                    ).strip()
                    pr_label = f"PR #{pr_num}" if pr_num else "PR"
                    summary = f"{pr_label} CI {ci_state} — awaiting operator merge approval"
                    if pr_branch:
                        summary = f"{pr_label} ({pr_branch}) CI {ci_state} — awaiting operator merge approval"
                    wake_key = f"pr_review:{pr_num or lane.lane_id}:{head_sha[:12]}"
                    self.ledger.finish_open_agent_tasks(
                        lane.lane_id,
                        stage="deliver",
                        status="completed",
                        outcome="pr_ci_passed",
                    )
                    self._clear_stale_stage_progress(fdir)
                    self._lane_idle_since.pop(lane.lane_id, None)
                    self._lane_watchdog_extensions.pop(lane.lane_id, None)
                    open_alerts = self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
                    has_open_review_alert = any(
                        a.source != "await_intake" and a.source not in LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES
                        for a in open_alerts
                    )
                    alert_created = False
                    if not has_open_review_alert and lane.last_ceo_wake_key != wake_key:
                        body_lines = [summary]
                        if pr_url:
                            body_lines.append(f"PR: {pr_url}")
                        if pr_branch:
                            body_lines.append(f"Branch: {pr_branch}")
                        body_lines.append(f"CI state: {ci_state}")
                        if head_sha:
                            body_lines.append(f"Head SHA: {head_sha[:12]}")
                        body_lines.append(
                            "Options:\n"
                            f"1) Merge PR on Forgejo (or run factory-ctl deliver-pr {lane.worktree_path} --approve-merge)\n"
                            "2) Request changes in the lane worktree\n"
                            "3) Close PR and cancel lane"
                        )
                        alert_title = f"{pr_label} ready for approval: {lane.lane_id}"
                        alert_body = "\n".join(body_lines)
                        _alert, alert_created = self.ledger.open_alert(
                            alert_title,
                            body=alert_body,
                            lane_id=lane.lane_id,
                            source="ceo_notify",
                            sound="request",
                            issue_id=lane.issue_id,
                            repo=lane.repo_name,
                            repo_path=lane.repo_root,
                            machine=lane.machine,
                            dedupe_key=f"pr_review:{lane.lane_id}:{pr_num or 'pr'}:{head_sha[:12]}",
                        )
                        if alert_created and not self.dry_run:
                            self.herdr.notification_show(
                                alert_title,
                                body=alert_body,
                                sound="request",
                            )
                        if alert_created:
                            self.ledger.record_event(
                                "pr_review_ready",
                                {
                                    "pr_number": pr_num,
                                    "pr_url": pr_url,
                                    "branch": pr_branch,
                                    "ci_state": ci_state,
                                    "head_sha": head_sha,
                                    "wake_key": wake_key,
                                },
                                lane_id=lane.lane_id,
                            )
                    self._drop_ceo_inbox_lane(lane.lane_id)
                    if (
                        not alert_created
                        and lane.status == "NEEDS_USER"
                        and lane.blocker_summary == summary
                        and lane.failure_category is None
                        and lane.last_ceo_wake_key == wake_key
                        and not lane.ceo_wake_pending
                        and not lane.ceo_wake_retries
                    ):
                        return lane
                    pr_updates: dict[str, Any] = {
                        "status": "NEEDS_USER",
                        "blocker_summary": summary,
                        "failure_category": None,
                        "ceo_wake_pending": 0,
                        "ceo_wake_retries": 0,
                        "last_ceo_wake_key": wake_key,
                        "last_ceo_wake_at": time.time(),
                    }
                    if alert_created:
                        pr_updates["human_escalations"] = lane.human_escalations + 1
                    return self.ledger.update_lane(lane.lane_id, **pr_updates)
                elif d_status in ("ci_failed", "ci_timeout") and pr_num:
                    failed_list = delivery.get("failed_checks") or []
                    detail = ", ".join(str(x) for x in failed_list[:2])
                    summary = f"PR #{pr_num} {d_status}" + (f": {detail}" if detail else "")
                    commit_sha = str(
                        delivery.get("commit_sha")
                        or delivery.get("source_sha")
                        or lane.last_candidate_sha
                        or ""
                    )
                    wake_key = f"deliver_ci:{pr_num}:{d_status}:{commit_sha[:12]}"
                    if lane.last_ceo_wake_key == wake_key:
                        if lane.status in ("NEEDS_CEO", "NEEDS_USER"):
                            return lane
                        if lane.status == "RUN":
                            return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)
                    if lane.blocker_summary != summary and not (lane.blocker_summary or "").startswith(
                        f"PR #{pr_num} CI failed (auto-routed"
                    ):
                        lane = self.ledger.update_lane(lane.lane_id, blocker_summary=summary)
                    if lane.build_pane and statuses.get(lane.build_pane) == "working":
                        return lane

                    routed_events = self.ledger.list_events(lane_id=lane.lane_id, kind="ci_failure_routed")
                    already_routed_sha = any(
                        str(ev.payload.get("commit_sha") or "") == commit_sha
                        and str(ev.payload.get("status") or "") == d_status
                        for ev in routed_events
                    )
                    if already_routed_sha and lane.status == "RUN":
                        return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)

                    ci_fail_path = fdir / "ci_failure.json"
                    ci_report = read_json(ci_fail_path) if ci_fail_path.is_file() else None
                    if isinstance(ci_report, dict) and commit_sha:
                        rep_sha = str(ci_report.get("commit_sha") or "").strip().lower()
                        want_sha = commit_sha.strip().lower()
                        if rep_sha and not (rep_sha == want_sha or rep_sha.startswith(want_sha) or want_sha.startswith(rep_sha)):
                            ci_report = None
                    if ci_report is None and (self.ci_log_collector is not None or not self.dry_run):
                        try:
                            if self.ci_log_collector is not None:
                                ci_report = self.ci_log_collector(wt, include_runner_logs=(d_status == "ci_timeout"))
                            else:
                                from .forgejo_logs import collect_worktree_ci_failure

                                ci_report = collect_worktree_ci_failure(
                                    wt,
                                    include_runner_logs=(d_status == "ci_timeout"),
                                )
                        except Exception as exc:
                            ci_report = {"available": False, "source": "unavailable", "errors": [str(exc)]}
                        if isinstance(ci_report, dict) and ci_report.get("available") and not ci_fail_path.is_file():
                            write_json(ci_fail_path, ci_report)
                        if isinstance(ci_report, dict) and ci_fail_path.is_file():
                            enriched_delivery = dict(delivery)
                            enriched_delivery["ci_failure_path"] = str(ci_fail_path)
                            enriched_delivery["ci_failure_source"] = str(ci_report.get("source") or "unavailable")
                            enriched_delivery["ci_failure_available"] = bool(ci_report.get("available"))
                            if ci_report.get("combined_summary"):
                                enriched_delivery["ci_failure_summary"] = str(ci_report["combined_summary"])[:1500]
                            write_json(fdir / "delivery.json", enriched_delivery)

                    ci_available = isinstance(ci_report, dict) and bool(ci_report.get("available"))
                    ci_summary = str(ci_report.get("combined_summary") or "").strip() if isinstance(ci_report, dict) else ""
                    gate5_decision: dict[str, Any] | None = None
                    if ci_available and ci_summary:
                        failed_tasks = list(ci_report.get("failed_tasks") or [])
                        first_task = failed_tasks[0] if failed_tasks and isinstance(failed_tasks[0], dict) else {}
                        job_name = str(
                            first_task.get("job_name")
                            or (failed_list[0] if failed_list else "ci")
                        )
                        from .forgejo_logs import _FAILED_TASK_STATUSES

                        raw_exit = first_task.get("exit_code")
                        task_status = str(first_task.get("status") or "").strip().lower()
                        fallback_exit: int | None = (
                            1 if (not task_status or task_status in _FAILED_TASK_STATUSES) else None
                        )
                        if isinstance(raw_exit, bool):
                            exit_code: int | None = fallback_exit
                        elif raw_exit is not None:
                            try:
                                exit_code = int(raw_exit)
                            except (TypeError, ValueError):
                                exit_code = fallback_exit
                        else:
                            exit_code = fallback_exit
                        cand_doc = read_json(fdir / "candidate.json") or {}
                        changed_paths = [str(p) for p in (cand_doc.get("files_changed") or []) if str(p).strip()]
                        auto_fixes_used = sum(
                            1
                            for ev in routed_events
                            if str(ev.payload.get("action") or "") == "fix_in_builder"
                        )
                        retries_used = sum(
                            1
                            for ev in routed_events
                            if str(ev.payload.get("action") or "") == "retry_ci"
                        )
                        gate5 = self.jev.gate5_ci_failure(
                            lane_id=lane.lane_id,
                            job_name=job_name,
                            exit_code=exit_code,
                            failure_summary=ci_summary,
                            changed_paths=changed_paths,
                            retries_used=retries_used,
                            active_override=self._jev_gate_override(lane, "ci_failure"),
                        )
                        gate5_decision = dict(gate5.decision)
                        self.ledger.record_event(
                            "ci_failure_decision",
                            {
                                "pr_number": pr_num,
                                "commit_sha": commit_sha,
                                "job_name": job_name,
                                "exit_code": exit_code,
                                "source": ci_report.get("source"),
                                "decision": gate5_decision,
                                "active": gate5.active,
                                "probabilities": gate5.probabilities,
                                "auto_fixes_used": auto_fixes_used,
                            },
                            lane_id=lane.lane_id,
                        )
                        max_auto_fixes = 2
                        if (
                            gate5.active
                            and gate5_decision.get("action") == "fix_in_builder"
                            and auto_fixes_used < max_auto_fixes
                            and lane.build_pane
                        ):
                            self.ledger.record_event(
                                "ci_failure_routed",
                                {
                                    "action": "fix_in_builder",
                                    "status": d_status,
                                    "pr_number": pr_num,
                                    "commit_sha": commit_sha,
                                    "job_name": job_name,
                                    "reason": gate5_decision.get("reason"),
                                    "attempt": auto_fixes_used + 1,
                                },
                                lane_id=lane.lane_id,
                            )
                            route_summary = f"PR #{pr_num} CI failed (auto-routed to builder #{auto_fixes_used + 1}/{max_auto_fixes}): {job_name}"
                            lane = self.ledger.update_lane(
                                lane.lane_id,
                                status="RUN",
                                blocker_summary=route_summary,
                            )
                            self._lane_idle_since.pop(lane.lane_id, None)
                            self._lane_watchdog_extensions.pop(lane.lane_id, None)
                            self.herdr.agent_prompt(
                                _agent_name("build", lane.lane_id),
                                f"{ci_fail_path} fix_ci",
                                wait=False,
                            )
                            return lane

                    self.ledger.finish_open_agent_tasks(lane.lane_id, stage="deliver", status="blocked", outcome=d_status)
                    failure_cat = classify_failure_category(summary, stage="deliver", status="NEEDS_CEO")
                    lane = self.ledger.update_lane(
                        lane.lane_id,
                        status="NEEDS_CEO",
                        blocker_summary=summary,
                        failure_category=failure_cat,
                    )
                    self._collect_lane_tokens_best_effort(lane)
                    self._lane_idle_since.pop(lane.lane_id, None)
                    self._lane_watchdog_extensions.pop(lane.lane_id, None)
                    packet: dict[str, Any] = {
                        "event": "BLOCKED",
                        "reason": d_status,
                        "lane_id": lane.lane_id,
                        "stage": "deliver",
                        "delivery_path": str(fdir / "delivery.json"),
                        "pr_number": pr_num,
                        "pr_url": str(delivery.get("pr_url") or "") or None,
                        "commit_sha": commit_sha or None,
                        "failed_checks": list(failed_list),
                        "failure": summary,
                        "needs_human": False,
                    }
                    if ci_fail_path.is_file():
                        packet["ci_failure_path"] = str(ci_fail_path)
                    if isinstance(ci_report, dict):
                        packet["ci_failure_source"] = str(ci_report.get("source") or "unavailable")
                        if ci_summary:
                            packet["ci_failure_summary"] = ci_summary[:1200]
                        if ci_report.get("errors") and not ci_available:
                            packet["ci_log_errors"] = list(ci_report["errors"])[:3]
                    if gate5_decision is not None:
                        packet["gate5_decision"] = gate5_decision
                    self._wake_ceo(lane, wake_key, packet, notify_user=False)
                    return self.ledger.get_lane(lane.lane_id) or lane
                elif (
                    d_status == "pushed_branch"
                    and lane.delivery_style == "pr_ci"
                    and lane.delivery_mode == "deliver"
                    and lane.build_pane
                    and statuses.get(lane.build_pane) != "working"
                ):
                    commit_sha = str(delivery.get("commit_sha") or "")
                    already_nudged = any(
                        str(ev.payload.get("commit_sha") or "") == commit_sha
                        for ev in self.ledger.list_events(lane_id=lane.lane_id, kind="deliver_pr_nudge")
                    )
                    if not already_nudged:
                        self.ledger.record_event(
                            "deliver_pr_nudge",
                            {"commit_sha": commit_sha, "branch": lane.branch},
                            lane_id=lane.lane_id,
                        )
                        lane = self.ledger.update_lane(
                            lane.lane_id,
                            blocker_summary="branch pushed; nudged deliver-pr",
                        )
                        self.herdr.agent_prompt(
                            _agent_name("build", lane.lane_id),
                            f"{fdir / 'delivery.json'} deliver-pr (run: factory-ctl deliver-pr .)",
                            wait=False,
                        )

        if lane.stage == "closeout":
            closeout = read_json(fdir / "closeout.json")
            if closeout and closeout.get("status") in ("done", "skipped"):
                honcho_check = assess_honcho_closeout(closeout, delivery_mode=lane.delivery_mode)
                honcho_failed = honcho_check["status"] == "failed" or (
                    self._require_honcho_enabled() and honcho_check["status"] == "missing"
                )
                if honcho_failed:
                    reason = str(honcho_check.get("reason") or "Honcho memory persistence failed")
                    _, created_alert = self.ledger.open_alert(
                        f"Honcho memory failed in {lane.lane_id}",
                        body=reason,
                        lane_id=lane.lane_id,
                        issue_id=lane.issue_id,
                        repo=lane.repo_name,
                        source="honcho_closeout_failed",
                        dedupe_key=f"honcho:{lane.lane_id}",
                    )
                    if created_alert:
                        self.ledger.record_event(
                            "honcho_closeout_failed",
                            {"status": honcho_check["status"], "reason": reason},
                            lane_id=lane.lane_id,
                        )
                        if not self.dry_run:
                            try:
                                self.herdr.notification_show(
                                    f"Honcho memory failed: {lane.lane_id}",
                                    body=reason[:200],
                                    sound="error",
                                )
                            except Exception:
                                pass
                    if self._require_honcho_enabled():
                        lane = self.ledger.update_lane(
                            lane.lane_id,
                            status="NEEDS_USER",
                            blocker_summary=f"Honcho memory failed: {reason[:160]}",
                        )
                        self._wake_ceo(
                            lane,
                            f"honcho_failed:{lane.last_candidate_sha or lane.lane_id}",
                            {
                                "event": "BLOCKED",
                                "lane_id": lane.lane_id,
                                "issue_id": lane.issue_id,
                                "stage": "closeout",
                                "failure": reason,
                                "needs_human": True,
                            },
                            notify_user=True,
                        )
                        return lane
                elif honcho_check["status"] == "ok":
                    self.ledger.resolve_alerts(
                        lane_id=lane.lane_id,
                        source="honcho_closeout_failed",
                        resolved_by="honcho_persisted",
                    )

                self._resolve_lane_alerts(lane.lane_id, resolved_by="lane_done")
                delivery = read_json(fdir / "delivery.json")
                wiki_enqueue_info: dict[str, Any] = {}
                if closeout.get("status") == "done" and (fdir / "wiki_delta.json").is_file():
                    wiki_enqueue_info = self._enqueue_lane_wiki_delta(lane, fdir, delivery)
                self.ledger.release_lock("wiki", lane.lane_id)
                self.ledger.finish_open_agent_tasks(
                    lane.lane_id,
                    stage="closeout",
                    status="completed",
                    outcome=str(closeout.get("status")),
                )
                self._clear_stale_stage_progress(fdir)
                release_gate = self._assess_lane_release_gate(
                    lane,
                    fdir=fdir,
                    delivery=delivery if isinstance(delivery, dict) else None,
                    ensure_tracked=True,
                )
                done_blocker: str | None = None
                if release_gate["state"] in ("waiting", "await_approval", "failed"):
                    done_blocker = self._format_release_gate_summary(release_gate)
                lane = self.ledger.update_lane(
                    lane.lane_id,
                    stage="done",
                    status="DONE",
                    blocker_summary=done_blocker,
                    completed_at=time.time(),
                )
                self._collect_lane_tokens_best_effort(lane)
                self.ledger.record_event(
                    "stage_transition",
                    {
                        "from_stage": "closeout",
                        "to_stage": "done",
                        "status": "DONE",
                        "closeout_status": closeout.get("status"),
                        "honcho_status": honcho_check["status"],
                        "reason": "closeout_complete",
                        **(
                            {
                                "release_gate": release_gate["state"],
                                "release_id": release_gate.get("release_id") or "",
                                "release_status": release_gate.get("release_status") or "",
                            }
                            if release_gate["state"] != "not_required"
                            else {}
                        ),
                        **({"honcho_error": honcho_check["reason"]} if honcho_failed else {}),
                        **({
                            "wiki_receipt_id": wiki_enqueue_info["receipt_id"],
                            "wiki_queue_status": wiki_enqueue_info["queue_status"],
                        } if wiki_enqueue_info.get("receipt_id") else {}),
                        **({"wiki_delta_error": wiki_enqueue_info["error"]} if wiki_enqueue_info.get("error") else {}),
                    },
                    lane_id=lane.lane_id,
                )
                if release_gate["state"] in ("waiting", "await_approval"):
                    self._ensure_deployments_visible_for_release()
                    return self.ledger.get_lane(lane.lane_id) or lane
                clean_done_ok = self._is_clean_auto_approvable_done(
                    lane,
                    delivery=delivery if isinstance(delivery, dict) else None,
                    closeout=closeout,
                    honcho_failed=honcho_failed,
                    wiki_enqueue_info=wiki_enqueue_info,
                    release_gate=release_gate,
                )
                if clean_done_ok:
                    self.approve_done(lane.lane_id, approved_by="auto_done")
                    return self.ledger.get_lane(lane.lane_id) or lane
                done_packet: dict[str, Any] = {
                    "event": "DONE",
                    "lane_id": lane.lane_id,
                    "issue_id": lane.issue_id,
                    "delivery_mode": lane.delivery_mode,
                    "closeout": closeout,
                    "honcho_status": honcho_check["status"],
                    "repair_rounds": lane.repair_rounds,
                }
                wake_key = f"done:{lane.last_candidate_sha or lane.lane_id}"
                if release_gate["state"] == "failed":
                    rel_id = str(release_gate.get("release_id") or lane.lane_id)
                    rel_st = str(release_gate.get("release_status") or release_gate.get("reason") or "failed")
                    wake_key = f"deploy_failed:{rel_id}:{rel_st}"
                    done_packet["release_gate"] = {
                        k: v for k, v in release_gate.items() if k != "release"
                    }
                if honcho_failed:
                    done_packet["honcho_error"] = honcho_check["reason"]
                if wiki_enqueue_info.get("receipt_id"):
                    done_packet["wiki_receipt_id"] = wiki_enqueue_info["receipt_id"]
                    done_packet["wiki_queue_status"] = wiki_enqueue_info["queue_status"]
                if wiki_enqueue_info.get("error"):
                    done_packet["wiki_delta_error"] = wiki_enqueue_info["error"]
                self._wake_ceo(
                    lane,
                    wake_key,
                    done_packet,
                )
                return self.ledger.get_lane(lane.lane_id) or lane

        return self._maybe_handle_stale_idle(lane, fdir=fdir, statuses=statuses)

    @staticmethod
    def _format_release_gate_summary(release_gate: Mapping[str, Any]) -> str:
        state = str(release_gate.get("state") or "")
        rid = str(release_gate.get("release_id") or "")
        rst = str(release_gate.get("release_status") or release_gate.get("reason") or "")
        label = f"{rid} ({rst})" if rid and rst else (rid or rst or "release")
        if state == "failed":
            return f"deploy_failed: {label}"
        return f"awaiting_deploy: {label}"

    @staticmethod
    def _lane_skips_release_deploy(
        lane: LaneRecord,
        *,
        fdir: Path,
        delivery: Mapping[str, Any] | None,
    ) -> bool:
        if lane.delivery_mode != "deliver":
            return True
        if isinstance(delivery, Mapping) and (delivery.get("skip_deploy") or delivery.get("no_deploy")):
            return True
        hq_doc = read_json(fdir / "hq_approved.json")
        if isinstance(hq_doc, Mapping) and hq_doc.get("skip_deploy"):
            return True
        task_doc = read_json(fdir / "task.json")
        if isinstance(task_doc, Mapping):
            if task_doc.get("skip_deploy") or task_doc.get("no_deploy"):
                return True
            note_text = " ".join(
                str(task_doc.get(k) or "")
                for k in ("user_note", "body", "title")
            )
            if re.search(
                r"(?:\[(?:no[-_ ]?deploy|skip[-_ ]?deploy)\]|\b(?:no[-_ ]deploy|skip[-_ ]deploy|do\s+not\s+deploy|don't\s+deploy)\b)",
                note_text,
                re.IGNORECASE,
            ):
                return True
        return False

    def _find_lane_release(
        self,
        lane: LaneRecord,
        *,
        delivery: Mapping[str, Any] | None,
    ) -> ReleaseRecord | None:
        matched = [
            r for r in self.ledger.list_releases(active_only=False)
            if r.lane_id == lane.lane_id
        ]
        if matched:
            matched.sort(key=lambda r: (float(r.created_at or 0.0), float(r.updated_at or 0.0)), reverse=True)
            return matched[0]
        if isinstance(delivery, Mapping):
            merged_sha = str(delivery.get("merge_commit_sha") or delivery.get("commit_sha") or "").strip()
            if merged_sha:
                return self.ledger.find_release_by_commit(lane.repo_name, merged_sha)
        return None

    def _is_release_manually_skipped(self, rel: ReleaseRecord) -> bool:
        for ev in reversed(self.ledger.list_events(lane_id=rel.lane_id, kind="release_skipped")):
            if isinstance(ev.payload, dict) and ev.payload.get("release_id") == rel.release_id:
                if ev.payload.get("manual") is True:
                    return True
                if str(ev.payload.get("reason") or "").strip().lower() == "skipped_by_user":
                    return True
        for ev in reversed(self.ledger.list_events(kind="release_skipped", limit=50)):
            if isinstance(ev.payload, dict) and ev.payload.get("release_id") == rel.release_id:
                if ev.payload.get("manual") is True:
                    return True
                if str(ev.payload.get("reason") or "").strip().lower() == "skipped_by_user":
                    return True
        return False

    def _assess_superseded_release(self, rel: ReleaseRecord) -> tuple[str | None, str]:
        detail_low = str(rel.rollout_detail or "").strip().lower()
        superseded_by = ""
        for ev in reversed(self.ledger.list_events(lane_id=rel.lane_id, kind="release_superseded")):
            if isinstance(ev.payload, dict) and ev.payload.get("release_id") == rel.release_id:
                superseded_by = str(ev.payload.get("superseded_by") or "").strip()
                break
        if superseded_by.startswith("overlay:") or "overlay already pinned at newer tag" in detail_low:
            return ("satisfied", "superseded_by_newer_overlay")
        is_superseded = bool(superseded_by) or ("superseded" in detail_low)
        if not is_superseded:
            return (None, "")
        newer_same_repo = [
            r
            for r in self.ledger.list_releases(active_only=False)
            if r.repo_name.strip().lower() == rel.repo_name.strip().lower()
            and r.release_id != rel.release_id
            and float(r.created_at or 0.0) >= float(rel.created_at or 0.0)
        ]
        if any(r.status == "deployed" for r in newer_same_repo):
            return ("satisfied", "superseded_by_deployed")
        if any(r.status in ("post_merge_ci", "watching_autodeploy", "deploying", "verifying_rollout") for r in newer_same_repo):
            return ("waiting", "waiting_for_superseding_release")
        if any(r.status == "await_deploy_approval" for r in newer_same_repo):
            return ("await_approval", "superseding_await_deploy_approval")
        return (None, "")

    def _assess_lane_release_gate(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        delivery: Mapping[str, Any] | None,
        ensure_tracked: bool = False,
    ) -> dict[str, Any]:
        if self._lane_skips_release_deploy(lane, fdir=fdir, delivery=delivery):
            return {"state": "not_required", "reason": "deploy_opted_out", "release_id": "", "release_status": "", "release": None}
        if not isinstance(delivery, Mapping) or delivery.get("status") != "delivered":
            return {"state": "not_required", "reason": "not_delivered", "release_id": "", "release_status": "", "release": None}

        target = resolve_deploy_target(
            lane.repo_name,
            config_path=self.releases.config_path,
            kube_repo_override=self.releases.kube_repo_override,
        )
        rel = self._find_lane_release(lane, delivery=delivery)
        merged_sha = str(delivery.get("merge_commit_sha") or delivery.get("commit_sha") or "").strip()
        if (
            target.trigger_paths
            and merged_sha
            and (rel is None or rel.status != "deployed")
            and not commit_matches_trigger_paths(
                Path(lane.repo_root), merged_sha, target.trigger_paths, base_branch=lane.base_branch
            )
        ):
            return {
                "state": "not_required",
                "reason": "trigger_paths_not_matched",
                "release_id": rel.release_id if rel is not None else "",
                "release_status": rel.status if rel is not None else "",
                "release": rel,
            }
        if rel is None and not target.stages:
            return {"state": "not_required", "reason": "no_deploy_target", "release_id": "", "release_status": "", "release": None}

        if rel is None and ensure_tracked and target.stages:
            if merged_sha:
                try:
                    rel = self.releases.track_release(
                        lane.repo_root,
                        merged_sha,
                        lane_id=lane.lane_id,
                        issue_id=lane.issue_id,
                        pr_number=int(delivery["pr_number"]) if delivery.get("pr_number") else None,
                        pr_url=str(delivery.get("pr_url") or "") or None,
                    )
                except Exception as exc:
                    return {
                        "state": "failed",
                        "reason": f"release_track_failed:{str(exc)[:120]}",
                        "release_id": "",
                        "release_status": "track_failed",
                        "release": None,
                    }

        if rel is None:
            if not target.stages:
                return {"state": "not_required", "reason": "no_deploy_target", "release_id": "", "release_status": "", "release": None}
            try:
                policy = resolve_repo_policy(lane.repo_root)
                if not policy.has_ci:
                    return {"state": "not_required", "reason": "repo_has_no_ci", "release_id": "", "release_status": "", "release": None}
            except Exception:
                return {"state": "not_required", "reason": "policy_unavailable", "release_id": "", "release_status": "", "release": None}
            return {
                "state": "failed",
                "reason": "missing_release_record",
                "release_id": "",
                "release_status": "missing",
                "release": None,
            }

        has_stages = bool(rel.stages or target.stages)
        if not has_stages:
            return {
                "state": "not_required",
                "reason": "no_deploy_stages",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }

        if rel.status == "deployed":
            return {
                "state": "satisfied",
                "reason": "deployed",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }
        if rel.status in ("post_merge_ci", "watching_autodeploy", "deploying", "verifying_rollout"):
            return {
                "state": "waiting",
                "reason": f"release_{rel.status}",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }
        if rel.status == "await_deploy_approval":
            return {
                "state": "await_approval",
                "reason": "await_deploy_approval",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }
        if rel.status in ("ci_failed", "deploy_failed", "rollout_failed"):
            return {
                "state": "failed",
                "reason": f"release_{rel.status}",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }
        if rel.status == "skipped":
            if not rel.stages and "trigger_paths" in (rel.rollout_detail or ""):
                return {
                    "state": "not_required",
                    "reason": "trigger_paths_not_matched",
                    "release_id": rel.release_id,
                    "release_status": rel.status,
                    "release": rel,
                }
            if self._is_release_manually_skipped(rel):
                return {
                    "state": "satisfied",
                    "reason": "operator_skipped",
                    "release_id": rel.release_id,
                    "release_status": rel.status,
                    "release": rel,
                }
            sup_state, sup_reason = self._assess_superseded_release(rel)
            if sup_state is not None:
                return {
                    "state": sup_state,
                    "reason": sup_reason,
                    "release_id": rel.release_id,
                    "release_status": rel.status,
                    "release": rel,
                }
            return {
                "state": "failed",
                "reason": "release_skipped_undeployed",
                "release_id": rel.release_id,
                "release_status": rel.status,
                "release": rel,
            }
        return {
            "state": "waiting",
            "reason": f"release_{rel.status}",
            "release_id": rel.release_id,
            "release_status": rel.status,
            "release": rel,
        }

    def _is_clean_auto_approvable_done(
        self,
        lane: LaneRecord,
        *,
        delivery: Mapping[str, Any] | None,
        closeout: Mapping[str, Any] | None,
        honcho_failed: bool,
        wiki_enqueue_info: Mapping[str, Any],
        release_gate: Mapping[str, Any] | None = None,
    ) -> bool:
        if not self._auto_approve_done_enabled():
            return False
        if honcho_failed or wiki_enqueue_info.get("error"):
            return False
        if isinstance(release_gate, Mapping) and release_gate.get("state") not in ("not_required", "satisfied"):
            return False
        open_alerts = self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
        if any(a.source not in LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES for a in open_alerts):
            return False
        if lane.delivery_mode == "local-only":
            wt = Path(lane.worktree_path)
            if not wt.exists():
                return False
            if not self._assess_local_only_worktree_safety(lane, wt=wt)["safe"]:
                return False
            fdir = factory_dir(wt)
            bead_closed = self._is_bead_closed(lane, fdir)
            closeout_complete = isinstance(closeout, Mapping) and closeout.get("status") in ("done", "skipped")
            return bool(bead_closed or closeout_complete)
        if not isinstance(delivery, Mapping):
            return False
        if delivery.get("status") != "delivered" or not bool(delivery.get("remote_verified")):
            return False
        if not isinstance(closeout, Mapping) or closeout.get("status") not in ("done", "skipped"):
            return False
        return True

    def approve_done(self, target: str, *, approved_by: str = "ceo", skip_deploy: bool = False) -> dict[str, Any]:
        """Record HQ approval for a DONE lane and nudge Orchestrator (or Brain in 2-pane) to close the Bead."""
        lane = self.find_lane(target)
        if lane is None:
            raise KeyError(f"Unknown lane: {target}")
        if lane.stage != "done" and lane.status != "DONE":
            raise RuntimeError(f"Lane {lane.lane_id} is in {lane.stage}/{lane.status}; expected done/DONE.")
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)
        if not skip_deploy:
            delivery = read_json(fdir / "delivery.json")
            release_gate = self._assess_lane_release_gate(
                lane,
                fdir=fdir,
                delivery=delivery if isinstance(delivery, dict) else None,
                ensure_tracked=False,
            )
            if release_gate["state"] in ("waiting", "await_approval", "failed"):
                raise RuntimeError(
                    f"Lane {lane.lane_id} cannot be approved done while prod release "
                    f"{release_gate.get('release_id') or lane.repo_name} is {release_gate.get('release_status') or release_gate['state']} "
                    f"({release_gate['reason']}). Wait for deployment or pass --skip-deploy."
                )
        cur_summary = (lane.blocker_summary or "").strip()
        if (
            is_cleanup_hold(lane)
            or cur_summary.startswith(("cleanup_retry", "awaiting_deploy:", "deploy_failed:"))
            or (fdir / "cleanup_audit.json").is_file()
        ):
            (fdir / "cleanup_audit.json").unlink(missing_ok=True)
            lane = self.ledger.update_lane(
                lane.lane_id,
                blocker_summary=None,
                last_ceo_wake_key=None,
                last_ceo_wake_at=None,
                ceo_wake_pending=0,
                ceo_wake_retries=0,
            )
        elif lane.ceo_wake_pending or lane.ceo_wake_retries:
            lane = self.ledger.update_lane(lane.lane_id, ceo_wake_pending=0, ceo_wake_retries=0)
        bead_closed = self._is_bead_closed(lane, fdir)
        nudged: str | None = None
        role_prompt: Path | None = None
        if not bead_closed:
            if lane.orch_pane:
                nudged = _agent_name("orch", lane.lane_id)
                role_prompt = self.prompts_dir / "orchestrator.md"
            elif lane.brain_pane:
                nudged = _agent_name("brain", lane.lane_id)
                role_prompt = self.prompts_dir / "brain.md"
        approval: dict[str, Any] = {
            "approved": True,
            "approved_by": approved_by,
            "lane_id": lane.lane_id,
            "issue_id": lane.issue_id,
            "approved_at": time.time(),
            "bead_closed": bead_closed,
            "close_bead_nudged": bool(nudged),
        }
        if skip_deploy:
            approval["skip_deploy"] = True
        write_json(fdir / "hq_approved.json", approval)
        if not self.ledger.list_events(lane_id=lane.lane_id, kind="hq_approved"):
            self.ledger.record_event("hq_approved", approval, lane_id=lane.lane_id)
        self._resolve_lane_alerts(lane.lane_id, resolved_by="approve_done")
        self._drop_ceo_inbox_lane(lane.lane_id)
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        if nudged and role_prompt:
            self.herdr.agent_prompt(
                _lane_prompt_target(lane, nudged),
                f"Load {role_prompt}. Read {fdir / 'hq_approved.json'} close_bead",
                wait=False,
            )
        return {
            "lane_id": lane.lane_id,
            "issue_id": lane.issue_id,
            "approved": True,
            "nudged": nudged,
            "bead_closed": bead_closed,
        }

    def _is_bead_closed(self, lane: LaneRecord, fdir: Path) -> bool:
        closed_doc = read_json(fdir / "bead_closed.json")
        if closed_doc and str(closed_doc.get("status") or "").lower() == "closed":
            return True
        if not self.dry_run:
            beads = _read_beads_issue(Path(lane.repo_root), lane.issue_id)
            if str(beads.get("status") or "").lower() == "closed":
                return True
        return False

    def _get_flash_router(self) -> FlashRouter | None:
        if self._explicit_flash_router is not None:
            return self._explicit_flash_router
        if self.dry_run:
            return None
        if self._lazy_flash_router is None:
            self._lazy_flash_router = FlashRouter(ledger=self.ledger)
        return self._lazy_flash_router

    def _cleanup_use_flash_enabled(self) -> bool:
        raw = os.environ.get("FACTORY_CLEANUP_USE_FLASH", "1").strip().lower()
        return raw not in ("0", "false", "no", "off")

    @staticmethod
    def _resolve_origin_base_sha(repo_root: str | Path, base_branch: str) -> str:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"origin/{base_branch}"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    @staticmethod
    def _delivery_fingerprint(delivery: Mapping[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(dict(delivery), ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _maybe_escalate_stale_done(
        self,
        lane: LaneRecord,
        *,
        reason: str,
        statuses: dict[str, str] | None,
    ) -> LaneRecord:
        if statuses is None:
            return lane
        pane_sts = [
            statuses[pid]
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid and pid in statuses
        ]
        if any(st in ("working", "blocked") for st in pane_sts):
            self._done_idle_since.pop(lane.lane_id, None)
            return lane
        key = f"{lane.completed_at or 0}:{reason}"
        wake_key = f"done_stale:{key}"
        if lane.last_ceo_wake_key == wake_key:
            return lane
        now = time.monotonic()
        prev = self._done_idle_since.get(lane.lane_id)
        if prev is None or prev[0] != key:
            self._done_idle_since[lane.lane_id] = (key, now)
            return lane
        idle_seconds = max(0.0, now - prev[1])
        if idle_seconds < self._stale_idle_threshold():
            return lane
        self._wake_ceo(
            lane,
            wake_key,
            {
                "event": "STALE",
                "lane_id": lane.lane_id,
                "stage": "done",
                "status": lane.status,
                "reason": reason,
                "idle_seconds": int(idle_seconds),
                "needs_human": False,
            },
            notify_user=False,
        )
        return self.ledger.get_lane(lane.lane_id) or lane

    def _record_cleanup_hold_outcome(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        head_sha: str,
        delivery_hash: str,
        origin_base_sha: str,
        prev_retries: int,
        gate6: Any,
        source: str,
        audit_reason: str,
        summary_reason: str | None = None,
        transient: bool,
        wake_key: str,
        extra_audit: Mapping[str, Any] | None = None,
        event_payload: Mapping[str, Any] | None = None,
    ) -> LaneRecord:
        blocker_reason = summary_reason if summary_reason is not None else audit_reason
        audit_doc: dict[str, Any] = {
            "audit_version": CLEANUP_AUDIT_VERSION,
            "audited_at": time.time(),
            "head_sha": head_sha,
            "delivery_hash": delivery_hash,
            "origin_base_sha": origin_base_sha,
            "verdict": "HOLD",
            "reason": audit_reason,
            "transient": transient,
            "retries": prev_retries,
            "jev_gate6": gate6.to_dict(),
        }
        if extra_audit:
            audit_doc.update(extra_audit)
        write_json(fdir / "cleanup_audit.json", audit_doc)
        ev_data = (
            dict(event_payload)
            if event_payload is not None
            else {"source": source, "reason": blocker_reason, "transient": transient, "retries": prev_retries}
        )
        self.ledger.record_event("cleanup_held", ev_data, lane_id=lane.lane_id)
        escalate = (not transient) or (prev_retries >= CLEANUP_TRANSIENT_MAX_RETRIES)
        if escalate:
            lane = self.ledger.update_lane(lane.lane_id, blocker_summary=f"cleanup_hold: {blocker_reason}")
            self._wake_ceo(
                lane,
                wake_key,
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": "cleanup",
                    "failure": blocker_reason,
                    "cleanup_audit_path": str(fdir / "cleanup_audit.json"),
                    "needs_human": False,
                },
                notify_user=False,
            )
        else:
            lane = self.ledger.update_lane(
                lane.lane_id,
                blocker_summary=f"cleanup_retry ({prev_retries + 1}/{CLEANUP_TRANSIENT_MAX_RETRIES}): {blocker_reason}",
            )
        return self.ledger.get_lane(lane.lane_id) or lane

    def _process_local_only_done_cleanup(
        self,
        lane: LaneRecord,
        *,
        agent_statuses: dict[str, str] | None = None,
    ) -> LaneRecord:
        wt = Path(lane.worktree_path).resolve()
        cwd = Path.cwd().resolve()
        if not wt.exists() or cwd == wt or wt in cwd.parents:
            return lane
        safety = self._assess_local_only_worktree_safety(lane, wt=wt)
        if not safety["safe"]:
            self._done_idle_since.pop(lane.lane_id, None)
            return lane
        wiki_lock = self.ledger.lock_status("wiki")
        if wiki_lock and wiki_lock.get("holder") == lane.lane_id:
            return self._maybe_escalate_stale_done(lane, reason="wiki_lock_held", statuses=agent_statuses)
        if agent_statuses is not None:
            pane_sts = [
                agent_statuses[pid]
                for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
                if pid and pid in agent_statuses
            ]
            if any(st in ("working", "blocked") for st in pane_sts):
                self._done_idle_since.pop(lane.lane_id, None)
                return lane
        fdir = wt / FACTORY_DIR_NAME
        bead_closed = self._is_bead_closed(lane, fdir)
        hq_doc = read_json(fdir / "hq_approved.json") or {}
        hq_approved = (fdir / "hq_approved.json").is_file() or bool(
            self.ledger.list_events(lane_id=lane.lane_id, kind="hq_approved")
        )
        closeout = read_json(fdir / "closeout.json") or {}
        closeout_complete = isinstance(closeout, Mapping) and closeout.get("status") in ("done", "skipped")
        close_target_pane = lane.orch_pane if lane.orch_pane else lane.brain_pane

        if bead_closed:
            cleanup_reason = "local_only_bead_closed_no_diff"
        elif hq_approved or closeout_complete:
            if not hq_approved and closeout_complete:
                honcho_check = assess_honcho_closeout(
                    closeout if isinstance(closeout, dict) else {},
                    delivery_mode=lane.delivery_mode,
                )
                honcho_failed = honcho_check["status"] == "failed" or (
                    self._require_honcho_enabled() and honcho_check["status"] == "missing"
                )
                if not self._is_clean_auto_approvable_done(
                    lane,
                    delivery=None,
                    closeout=closeout if isinstance(closeout, dict) else None,
                    honcho_failed=honcho_failed,
                    wiki_enqueue_info={},
                    release_gate=None,
                ):
                    return lane
                app = self.approve_done(lane.lane_id, approved_by="auto_done")
                hq_doc = read_json(fdir / "hq_approved.json") or {}
                hq_approved = True
                if app.get("nudged") and agent_statuses and close_target_pane and close_target_pane in agent_statuses:
                    return self.ledger.get_lane(lane.lane_id) or lane
            if hq_approved and not bead_closed:
                approved_at = float(hq_doc.get("approved_at") or 0.0) if isinstance(hq_doc, Mapping) else 0.0
                close_bead_nudged = bool(hq_doc.get("close_bead_nudged")) if isinstance(hq_doc, Mapping) else False
                if (
                    agent_statuses
                    and close_target_pane
                    and close_target_pane in agent_statuses
                    and close_bead_nudged
                    and (time.time() - approved_at) < self._local_only_close_bead_grace_seconds()
                ):
                    return lane
            cleanup_reason = "local_only_hq_approved_no_diff" if hq_approved else "local_only_closeout_complete_no_diff"
        else:
            self._done_idle_since.pop(lane.lane_id, None)
            return lane

        self._done_idle_since.pop(lane.lane_id, None)
        audit_doc = {
            "audit_version": CLEANUP_AUDIT_VERSION,
            "audited_at": time.time(),
            "head_sha": safety["head_sha"],
            "verdict": "APPROVE",
            "reason": cleanup_reason,
            "delivery_mode": "local-only",
            "bead_closed": bead_closed,
            "hq_approved": hq_approved,
            "closeout_complete": closeout_complete,
            "contained_in_ref": safety["contained_in_ref"],
        }
        write_json(fdir / "cleanup_audit.json", audit_doc)
        self.ledger.record_event("local_only_cleanup_approved", audit_doc, lane_id=lane.lane_id)
        self.cleanup(lane.lane_id, expected_source_sha=safety["head_sha"])
        self._done_idle_since.pop(lane.lane_id, None)
        self.herdr.notification_show(
            f"Factory cleaned: {lane.lane_id}",
            body=f"Local-only lane {lane.issue_id} cleaned (zero unmerged diff).",
            sound="done",
        )
        return self.ledger.get_lane(lane.lane_id) or lane

    def _process_done_cleanup(
        self,
        lane: LaneRecord,
        *,
        agent_statuses: dict[str, str] | None = None,
    ) -> LaneRecord:
        if lane.stage != "done" or lane.status != "DONE":
            self._done_idle_since.pop(lane.lane_id, None)
            return lane
        if lane.delivery_mode == "local-only":
            return self._process_local_only_done_cleanup(lane, agent_statuses=agent_statuses)
        wt = Path(lane.worktree_path).resolve()
        cwd = Path.cwd().resolve()
        if not wt.exists() or cwd == wt or wt in cwd.parents:
            return lane
        fdir = wt / FACTORY_DIR_NAME
        delivery = read_json(fdir / "delivery.json") or {}
        closeout = read_json(fdir / "closeout.json") or {}
        hq_approved = (fdir / "hq_approved.json").is_file() or bool(
            self.ledger.list_events(lane_id=lane.lane_id, kind="hq_approved")
        )

        release_gate = self._assess_lane_release_gate(
            lane,
            fdir=fdir,
            delivery=delivery if isinstance(delivery, dict) else None,
            ensure_tracked=True,
        )
        if release_gate["state"] in ("waiting", "await_approval"):
            self._done_idle_since.pop(lane.lane_id, None)
            summary = self._format_release_gate_summary(release_gate)
            if lane.blocker_summary != summary:
                lane = self.ledger.update_lane(lane.lane_id, blocker_summary=summary)
            return lane
        if release_gate["state"] == "failed":
            self._done_idle_since.pop(lane.lane_id, None)
            summary = self._format_release_gate_summary(release_gate)
            if lane.blocker_summary != summary:
                lane = self.ledger.update_lane(lane.lane_id, blocker_summary=summary)
            if not hq_approved:
                rel_id = str(release_gate.get("release_id") or lane.lane_id)
                rel_st = str(release_gate.get("release_status") or release_gate.get("reason") or "failed")
                self._wake_ceo(
                    lane,
                    f"deploy_failed:{rel_id}:{rel_st}",
                    {
                        "event": "DONE",
                        "lane_id": lane.lane_id,
                        "issue_id": lane.issue_id,
                        "delivery_mode": lane.delivery_mode,
                        "closeout": closeout,
                        "release_gate": {k: v for k, v in release_gate.items() if k != "release"},
                        "repair_rounds": lane.repair_rounds,
                    },
                    notify_user=False,
                )
            return self.ledger.get_lane(lane.lane_id) or lane
        if release_gate["state"] == "satisfied":
            cur_sum = (lane.blocker_summary or "").strip()
            if cur_sum.startswith(("awaiting_deploy:", "deploy_failed:")):
                lane = self.ledger.update_lane(lane.lane_id, blocker_summary=None)
            if not hq_approved:
                honcho_check = assess_honcho_closeout(
                    closeout if isinstance(closeout, dict) else {},
                    delivery_mode=lane.delivery_mode,
                )
                honcho_failed = honcho_check["status"] == "failed" or (
                    self._require_honcho_enabled() and honcho_check["status"] == "missing"
                )
                clean_done_ok = self._is_clean_auto_approvable_done(
                    lane,
                    delivery=delivery if isinstance(delivery, dict) else None,
                    closeout=closeout if isinstance(closeout, dict) else None,
                    honcho_failed=honcho_failed,
                    wiki_enqueue_info={},
                    release_gate=release_gate,
                )
                if clean_done_ok:
                    self.approve_done(lane.lane_id, approved_by="auto_done")
                    return self.ledger.get_lane(lane.lane_id) or lane
                self._wake_ceo(
                    lane,
                    f"done:{lane.last_candidate_sha or lane.lane_id}:deployed",
                    {
                        "event": "DONE",
                        "lane_id": lane.lane_id,
                        "issue_id": lane.issue_id,
                        "delivery_mode": lane.delivery_mode,
                        "closeout": closeout,
                        "release_gate": {k: v for k, v in release_gate.items() if k != "release"},
                        "repair_rounds": lane.repair_rounds,
                    },
                )
                return self.ledger.get_lane(lane.lane_id) or lane

        if not hq_approved:
            return self._maybe_escalate_stale_done(lane, reason="missing_hq_approval", statuses=agent_statuses)
        bead_closed = self._is_bead_closed(lane, fdir)
        if not bead_closed:
            blocker_path = fdir / "blocker.json"
            if blocker_path.is_file():
                blocker = read_json(blocker_path)
                if isinstance(blocker, dict) and (blocker.get("failure") or blocker.get("options")):
                    hq_path = fdir / "hq_approved.json"
                    try:
                        blocker_is_newer = (
                            not hq_path.is_file()
                            or blocker_path.stat().st_mtime >= hq_path.stat().st_mtime
                        )
                    except OSError:
                        blocker_is_newer = True
                    if blocker_is_newer:
                        self._done_idle_since.pop(lane.lane_id, None)
                        raw_hash = hashlib.sha256(
                            json.dumps(blocker, sort_keys=True, ensure_ascii=False).encode("utf-8")
                        ).hexdigest()[:12]
                        failure_text = str(blocker.get("failure") or "close gate blocked").strip()
                        summary = f"done_blocker: {failure_text[:140]}"
                        if lane.blocker_summary != summary:
                            lane = self.ledger.update_lane(lane.lane_id, blocker_summary=summary)
                        self._wake_ceo(
                            lane,
                            f"done_blocker:{raw_hash}",
                            {
                                "event": "BLOCKED",
                                "lane_id": lane.lane_id,
                                "issue_id": lane.issue_id,
                                "stage": "done",
                                "status": lane.status,
                                "reason": "bead_not_closed_blocker",
                                "blocker": blocker,
                                "needs_human": bool(blocker.get("needs_human", False)),
                            },
                            notify_user=bool(blocker.get("needs_human", False)),
                        )
                        return self.ledger.get_lane(lane.lane_id) or lane
            return self._maybe_escalate_stale_done(lane, reason="bead_not_closed", statuses=agent_statuses)

        if delivery.get("status") != "delivered" or not bool(delivery.get("remote_verified")):
            return self._maybe_escalate_stale_done(lane, reason="delivery_unverified", statuses=agent_statuses)
        if closeout.get("status") not in ("done", "skipped"):
            return self._maybe_escalate_stale_done(lane, reason="closeout_incomplete", statuses=agent_statuses)

        wiki_lock = self.ledger.lock_status("wiki")
        wiki_held_by_lane = bool(wiki_lock and wiki_lock.get("holder") == lane.lane_id)
        if wiki_held_by_lane:
            return self._maybe_escalate_stale_done(lane, reason="wiki_lock_held", statuses=agent_statuses)

        status_proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            check=False,
        )
        dirty_files = [
            ln[3:].strip()
            for ln in status_proc.stdout.splitlines()
            if ln.strip() and not ln[3:].strip().startswith(f"{FACTORY_DIR_NAME}/")
        ]
        if dirty_files:
            return self._maybe_escalate_stale_done(
                lane,
                reason=f"dirty_worktree:{','.join(dirty_files[:3])}",
                statuses=agent_statuses,
            )

        self._done_idle_since.pop(lane.lane_id, None)

        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            check=False,
        )
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        if not head_sha:
            return lane

        delivery_hash = self._delivery_fingerprint(delivery)
        origin_base_sha = self._resolve_origin_base_sha(lane.repo_root, lane.base_branch)

        prev_audit = read_json(fdir / "cleanup_audit.json")
        prev_retries = 0
        if (
            prev_audit
            and prev_audit.get("head_sha") == head_sha
            and prev_audit.get("verdict") == "HOLD"
            and prev_audit.get("audit_version") == CLEANUP_AUDIT_VERSION
        ):
            prev_deliv_hash = str(prev_audit.get("delivery_hash") or "")
            prev_origin_sha = str(prev_audit.get("origin_base_sha") or "")
            inputs_changed = bool(
                (prev_deliv_hash and prev_deliv_hash != delivery_hash)
                or (prev_origin_sha and origin_base_sha and prev_origin_sha != origin_base_sha)
            )
            if not inputs_changed:
                is_transient = bool(prev_audit.get("transient"))
                prev_retries = int(prev_audit.get("retries") or 0)
                audited_at = float(prev_audit.get("audited_at") or 0.0)
                if not is_transient:
                    return lane
                retry_wait_s = (
                    CLEANUP_TRANSIENT_RETRY_S
                    if prev_retries < CLEANUP_TRANSIENT_MAX_RETRIES
                    else CLEANUP_TRANSIENT_COOLDOWN_RETRY_S
                )
                if (time.time() - audited_at) < retry_wait_s:
                    return lane
                prev_retries += 1

        effective_delivery_style = str(delivery.get("delivery_style") or lane.delivery_style or "").strip()
        gate6_delivery = dict(delivery)
        if effective_delivery_style and not gate6_delivery.get("delivery_style"):
            gate6_delivery["delivery_style"] = effective_delivery_style

        gate6 = self.jev.gate6_cleanup_ready(
            lane_id=lane.lane_id,
            delivery_mode=lane.delivery_mode,
            delivery_style=effective_delivery_style,
            hq_approved=hq_approved,
            bead_closed=bead_closed,
            delivery=gate6_delivery,
            closeout=closeout,
            dirty_files=dirty_files,
            wiki_lock_held_by_lane=wiki_held_by_lane,
            active_override=self._jev_gate_override(lane, "cleanup_ready"),
        )
        if gate6.decision.get("action") != "approve":
            reason = str(gate6.decision.get("reason") or "jev_cleanup_hold")
            gate6_transient = bool(gate6.decision.get("transient"))
            return self._record_cleanup_hold_outcome(
                lane,
                fdir=fdir,
                head_sha=head_sha,
                delivery_hash=delivery_hash,
                origin_base_sha=origin_base_sha,
                prev_retries=prev_retries,
                gate6=gate6,
                source="jev_gate6",
                audit_reason=reason,
                transient=gate6_transient,
                wake_key=f"cleanup_hold:{head_sha}",
                event_payload={"source": "jev_gate6", "reason": reason},
            )

        fetch_proc = run_git_with_transient_retry(
            lambda: subprocess.run(
                ["git", "fetch", "origin", lane.base_branch],
                cwd=str(lane.repo_root),
                capture_output=True,
                text=True,
                timeout=DEFAULT_GIT_FETCH_TIMEOUT_S,
                check=False,
            ),
        )
        if fetch_proc.returncode != 0:
            fetch_err = (fetch_proc.stderr or fetch_proc.stdout or "").strip()[:160]
            reason = "git_fetch_failed" if not fetch_err else f"git_fetch_failed: {fetch_err}"
            return self._record_cleanup_hold_outcome(
                lane,
                fdir=fdir,
                head_sha=head_sha,
                delivery_hash=delivery_hash,
                origin_base_sha=origin_base_sha,
                prev_retries=prev_retries,
                gate6=gate6,
                source="hard_gate",
                audit_reason=reason,
                transient=True,
                wake_key=f"cleanup_hold:{head_sha}:git_fetch_failed",
            )

        origin_base_sha = self._resolve_origin_base_sha(lane.repo_root, lane.base_branch) or origin_base_sha

        delivered_sha = str(delivery.get("commit_sha") or "")
        delivered_on_remote = False
        if delivered_sha:
            anc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", delivered_sha, f"origin/{lane.base_branch}"],
                cwd=str(lane.repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            delivered_on_remote = anc.returncode == 0
            if (
                not delivered_on_remote
                and delivery.get("mode") == "pr"
                and isinstance(delivery.get("branch"), str)
                and delivery["branch"]
                and delivery["branch"] != lane.base_branch
            ):
                pr_branch = delivery["branch"]
                pr_fetch = run_git_with_transient_retry(
                    lambda: subprocess.run(
                        ["git", "fetch", "origin", pr_branch],
                        cwd=str(lane.repo_root),
                        capture_output=True,
                        text=True,
                        timeout=DEFAULT_GIT_FETCH_TIMEOUT_S,
                        check=False,
                    ),
                )
                if pr_fetch.returncode == 0:
                    pr_anc = subprocess.run(
                        ["git", "merge-base", "--is-ancestor", delivered_sha, f"origin/{pr_branch}"],
                        cwd=str(lane.repo_root),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    delivered_on_remote = pr_anc.returncode == 0

        head_on_remote = False
        if head_sha:
            hanc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", head_sha, f"origin/{lane.base_branch}"],
                cwd=str(lane.repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            head_on_remote = hanc.returncode == 0

        squash_claim = (
            bool(delivery.get("squash"))
            or effective_delivery_style in ("server_pr_ship", "pr_ci")
            or bool(delivery.get("merge_commit_sha"))
            or (bool(head_sha) and str(delivery.get("source_sha") or "") == head_sha)
        )
        squash_delivered = False
        if delivered_on_remote and squash_claim and lane.base_sha and delivered_sha and delivered_sha != lane.base_sha:
            # Verify the delivered commit is strictly newer than base_sha so a
            # forged delivery.json claiming base_sha (or older) cannot bypass.
            not_base_anc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", delivered_sha, lane.base_sha],
                cwd=str(lane.repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            squash_delivered = not_base_anc.returncode == 1

        pr_branch_delivered = bool(
            delivered_on_remote
            and delivery.get("mode") == "pr"
            and head_sha
            and delivered_sha == head_sha
        )
        head_contained = bool(head_on_remote or squash_delivered or pr_branch_delivered)

        if not delivered_on_remote or not head_contained:
            hard_reason = (
                "delivered commit not present on origin base"
                if not delivered_on_remote
                else "worktree HEAD not present on origin base"
            )
            return self._record_cleanup_hold_outcome(
                lane,
                fdir=fdir,
                head_sha=head_sha,
                delivery_hash=delivery_hash,
                origin_base_sha=origin_base_sha,
                prev_retries=prev_retries,
                gate6=gate6,
                source="hard_gate",
                audit_reason=f"hard_gate: {hard_reason}",
                summary_reason=hard_reason,
                transient=False,
                wake_key=f"cleanup_hold:{head_sha}:hard_gate",
                extra_audit={
                    "delivered_on_remote": delivered_on_remote,
                    "head_on_remote": head_on_remote,
                    "squash_delivered": squash_delivered,
                    "head_contained": head_contained,
                },
                event_payload={"source": "hard_gate", "reason": hard_reason},
            )

        cleanup_summary = {
            "lane_id": lane.lane_id,
            "issue_id": lane.issue_id,
            "delivery_mode": lane.delivery_mode,
            "delivery_style": effective_delivery_style,
            "head_sha": head_sha,
            "delivered_commit_ancestor_of_origin_base": delivered_on_remote,
            "worktree_head_ancestor_of_origin_base": head_on_remote,
            "head_contained_on_remote": head_contained,
            "squash_delivered": squash_delivered,
            "hq_approved": hq_approved,
            "bead_closed": bead_closed,
            "delivery": delivery,
            "closeout": closeout,
            "dirty_files": dirty_files,
            "wiki_lock_held_by_lane": wiki_held_by_lane,
        }
        cleanup_kwargs: dict[str, Any] = {
            "summary": cleanup_summary,
            "model": MODEL_ORCHESTRATOR,
            "effort": model_effort_for(MODEL_ORCHESTRATOR, default="xhigh"),
            "dry_run": self.dry_run,
        }
        if self.cleanup_auditor is run_cleanup_audit and self._cleanup_use_flash_enabled():
            cleanup_kwargs["flash_router"] = self._get_flash_router()
        audit = self.cleanup_auditor(wt, **cleanup_kwargs)
        if (
            not self.dry_run
            and isinstance(audit, Mapping)
            and isinstance(audit.get("usage"), Mapping)
            and not audit.get("usage_recorded")
        ):
            audit_runtime = str(audit.get("runtime") or "agy")
            audit_source = "opencode_api" if audit_runtime != "agy" else "agy_stream_json"
            self._record_cold_audit_token_usage(
                lane.lane_id,
                role="cleanup",
                model=str(audit.get("model") or MODEL_ORCHESTRATOR),
                session_id=str(audit.get("conversation_id") or f"cleanup:{head_sha[:12]}:{prev_retries}"),
                usage=audit["usage"],
                api_calls=int(audit.get("api_calls") or 1),
                runtime=audit_runtime,
                source=audit_source,
            )
        verdict = str(audit.get("verdict") or "HOLD").upper()
        reason = str(audit.get("reason") or "cleanup_audit_hold")
        transient = bool(audit.get("transient"))
        if verdict != "APPROVE":
            return self._record_cleanup_hold_outcome(
                lane,
                fdir=fdir,
                head_sha=head_sha,
                delivery_hash=delivery_hash,
                origin_base_sha=origin_base_sha,
                prev_retries=prev_retries,
                gate6=gate6,
                source="cleanup_audit",
                audit_reason=reason,
                transient=transient,
                wake_key=f"cleanup_hold:{head_sha}:{CLEANUP_AUDIT_VERSION}",
                extra_audit={"cleanup_audit": audit},
            )

        write_json(
            fdir / "cleanup_audit.json",
            {
                "audit_version": CLEANUP_AUDIT_VERSION,
                "audited_at": time.time(),
                "head_sha": head_sha,
                "delivery_hash": delivery_hash,
                "origin_base_sha": origin_base_sha,
                "verdict": verdict,
                "reason": reason,
                "transient": transient,
                "retries": prev_retries,
                "jev_gate6": gate6.to_dict(),
                "cleanup_audit": audit,
            },
        )
        self.cleanup(lane.lane_id, expected_source_sha=head_sha)
        self._done_idle_since.pop(lane.lane_id, None)
        self.herdr.notification_show(
            f"Factory cleaned: {lane.lane_id}",
            body=f"Bead {lane.issue_id} closed and workspace removed.",
            sound="done",
        )
        return self.ledger.get_lane(lane.lane_id) or lane

    def _reject_candidate_checks(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        checks: list[Any],
        checks_sha: str,
        candidate_sha: str = "",
    ) -> LaneRecord:
        """A3: refuse to submit a candidate whose checks are missing or failing.

        Keeps the lane in ``implement`` and nudges the builder to fix checks,
        without incrementing ``repair_rounds``. The rejection is deduped per
        candidate SHA, checks digest, stage, and repair round so the same
        frozen checks set is not re-nudged on every tick while later rounds
        or stages still get rejected.
        """
        rejected_path = fdir / "checks_rejected.json"
        prev_rejected = read_json(rejected_path) or {}
        if (
            str(prev_rejected.get("checks_sha256") or "") == checks_sha
            and str(prev_rejected.get("candidate_sha256") or "") == candidate_sha
            and str(prev_rejected.get("stage") or "") == lane.stage
            and int(prev_rejected.get("repair_rounds") or 0) == lane.repair_rounds
        ):
            return lane
        checks_list = checks or []
        missing = not checks_list
        failed = [
            (c.get("command") or c.get("name") or f"check[{i}]")
            for i, c in enumerate(checks_list)
            if not (isinstance(c, dict) and c.get("exit_code") == 0)
        ]
        write_json(
            rejected_path,
            {
                "candidate_sha256": candidate_sha,
                "checks_sha256": checks_sha,
                "stage": lane.stage,
                "repair_rounds": lane.repair_rounds,
                "rejected_at": time.time(),
                "checks_missing": missing,
                "failed_checks": failed,
            },
        )
        self.ledger.finish_open_agent_tasks(
            lane.lane_id, role="build", status="completed", outcome="checks_rejected"
        )
        self.ledger.record_event(
            "stage_transition",
            {
                "from_stage": lane.stage,
                "to_stage": "implement",
                "status": "RUN",
                "reason": "checks_rejected",
                "checks_missing": missing,
                "failed_checks": failed,
            },
            lane_id=lane.lane_id,
        )
        if lane.stage != "implement":
            updates: dict[str, Any] = {
                "stage": "implement",
                "status": "RUN",
                "blocker_summary": None,
                "ceo_wake_pending": 0,
                "ceo_wake_retries": 0,
            }
            if lane.last_ceo_wake_key and str(lane.last_ceo_wake_key).startswith(("cap:", "block:")):
                updates["last_ceo_wake_key"] = None
                updates["last_ceo_wake_at"] = None
            lane = self.ledger.update_lane(lane.lane_id, **updates)
        elif lane.ceo_wake_pending or lane.ceo_wake_retries:
            lane = self.ledger.update_lane(lane.lane_id, ceo_wake_pending=0, ceo_wake_retries=0)
        self._drop_ceo_inbox_lane(lane.lane_id)
        self.ledger.start_agent_task(
            lane_id=lane.lane_id,
            role="build",
            stage="implement",
            action="fix_checks",
            attempt=lane.repair_rounds + 1,
            model=lane.builder_model,
            pane_id=lane.build_pane,
        )
        if lane.build_pane:
            self.herdr.agent_prompt(
                _agent_name("build", lane.lane_id),
                f"{fdir / 'checks.json'} fix_checks",
                wait=False,
            )
        return lane

    def _record_cold_audit_token_usage(
        self,
        lane_id: str,
        *,
        role: str,
        model: str,
        session_id: str,
        usage: Mapping[str, Any],
        api_calls: int,
        runtime: str = "agy",
        source: str = "agy_stream_json",
    ) -> None:
        self.ledger.upsert_token_usage(
            lane_id=lane_id,
            scope="cold_audit",
            runtime=runtime,
            role=role,
            model=model,
            session_id=session_id,
            status="observed",
            input_tokens=int(usage.get("input_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
            api_calls=max(1, int(api_calls or 1)),
            cost_usd=None,
            source=source,
        )

    def _sync_lane_base_sha_record(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        new_base_sha: str,
        task_raw: dict[str, Any] | None,
    ) -> LaneRecord:
        old_base_sha = lane.base_sha
        lane = self.ledger.update_lane(lane.lane_id, base_sha=new_base_sha)
        if task_raw is not None:
            old_task_base = str(task_raw.get("base_sha") or "").strip()
            if old_task_base != new_base_sha:
                if old_task_base:
                    task_raw.setdefault("initial_base_sha", old_task_base)
                task_raw["base_sha"] = new_base_sha
                write_json(fdir / "task.json", task_raw)
        self.ledger.record_event(
            "lane_base_sha_refreshed",
            {
                "old_base_sha": old_base_sha,
                "new_base_sha": new_base_sha,
                "stage": lane.stage,
            },
            lane_id=lane.lane_id,
        )
        return lane

    def _resolve_effective_base_sha(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        wt: Path,
    ) -> tuple[LaneRecord, str]:
        cand_raw = read_json(fdir / "candidate.json") or {}
        task_raw = read_json(fdir / "task.json")
        task_dict = task_raw if isinstance(task_raw, dict) else {}
        candidate_override = str(cand_raw.get("base_sha") or task_dict.get("base_sha") or "").strip()
        if not candidate_override:
            return lane, lane.base_sha
        base_ref = str(task_dict.get("base_ref") or "").strip() or None
        try:
            resolved, changed = resolve_and_validate_base_sha(
                wt,
                candidate_override,
                current_base_sha=lane.base_sha,
                base_branch=lane.base_branch,
                base_ref=base_ref,
            )
        except ValueError as exc:
            self.ledger.record_event(
                "lane_base_sha_rejected",
                {
                    "attempted_base_sha": candidate_override,
                    "current_base_sha": lane.base_sha,
                    "error": str(exc),
                    "stage": lane.stage,
                },
                lane_id=lane.lane_id,
            )
            return lane, lane.base_sha
        if changed or resolved != lane.base_sha:
            lane = self._sync_lane_base_sha_record(
                lane,
                fdir=fdir,
                new_base_sha=resolved,
                task_raw=task_raw if isinstance(task_raw, dict) else None,
            )
        return lane, resolved

    def sync_lane_base_sha(self, target: str, base_sha: str) -> LaneRecord | None:
        lane = self._find_lane_by_target(target)
        if lane is None:
            return None
        wt = Path(lane.worktree_path)
        fdir = wt / FACTORY_DIR_NAME
        task_raw = read_json(fdir / "task.json")
        task_dict = task_raw if isinstance(task_raw, dict) else {}
        base_ref = str(task_dict.get("base_ref") or "").strip() or None
        resolved, changed = resolve_and_validate_base_sha(
            wt,
            base_sha,
            current_base_sha=lane.base_sha,
            base_branch=lane.base_branch,
            base_ref=base_ref,
        )
        if changed or resolved != lane.base_sha:
            lane = self._sync_lane_base_sha_record(
                lane,
                fdir=fdir,
                new_base_sha=resolved,
                task_raw=task_raw if isinstance(task_raw, dict) else None,
            )
        return lane

    def _submit_candidate_for_review(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        wt: Path,
        checks: list[Any],
        from_stage: str,
        allow_checks_only: bool,
    ) -> tuple[LaneRecord, bool]:
        lane, effective_base_sha = self._resolve_effective_base_sha(lane, fdir=fdir, wt=wt)
        frozen = freeze_candidate(wt, effective_base_sha, checks=checks)
        sha = str(frozen["candidate_sha256"])
        checks_sha = _checks_digest(checks)
        prev_sub = read_json(fdir / "review_submission.json") or {}
        prev_sub_checks = str(prev_sub.get("checks_sha256") or "")
        checks_changed = allow_checks_only and bool(prev_sub_checks) and checks_sha != prev_sub_checks
        checks_all_passed = bool(checks) and all(
            isinstance(c, dict) and c.get("exit_code") == 0 for c in checks
        )
        if not checks_all_passed:
            lane = self._reject_candidate_checks(
                lane, fdir=fdir, checks=checks, checks_sha=checks_sha, candidate_sha=sha
            )
            return lane, False
        (fdir / "checks_rejected.json").unlink(missing_ok=True)
        legacy_checks_rereview = (
            allow_checks_only
            and not prev_sub_checks
            and lane.repair_rounds > 0
            and sha == lane.last_candidate_sha
            and checks_all_passed
            and (fdir / "review.md").is_file()
        )
        if not (sha != lane.last_candidate_sha or checks_changed or legacy_checks_rereview):
            return lane, False
        (fdir / "review.format_error.json").unlink(missing_ok=True)
        reason = "candidate_checks_refrozen" if sha == lane.last_candidate_sha else "candidate_frozen"
        review_path = fdir / "review.md"
        if review_path.is_file():
            review_path.replace(fdir / "review.prev.md")
        delivery_path = fdir / "delivery.json"
        if delivery_path.is_file():
            prev_delivery = read_json(delivery_path) or {}
            if prev_delivery.get("status") != "delivered":
                delivery_path.replace(fdir / "delivery.prev.json")
        ci_failure_path = fdir / "ci_failure.json"
        if ci_failure_path.is_file():
            ci_failure_path.replace(fdir / "ci_failure.prev.json")
        write_json(
            fdir / "review_submission.json",
            {
                "candidate_sha256": sha,
                "prev_candidate_sha256": lane.last_candidate_sha,
                "checks_sha256": checks_sha,
                "submitted_at": time.time(),
            },
        )
        preflight_candidate(wt, expected_sha=sha, base_branch=lane.base_branch, write_artifact=True)
        diff_text = (fdir / "diff.patch").read_text(encoding="utf-8", errors="replace")
        task = read_json(fdir / "task.json") or {}
        gate4 = self.jev.gate4_diff_risk(
            lane_id=lane.lane_id,
            candidate_sha=sha,
            issue={"id": lane.issue_id, "title": task.get("title", ""), "body": task.get("body", "")},
            diff_text=diff_text,
            changed_paths=list(frozen.get("files_changed", [])),
            computed=dict(frozen.get("computed", {})),
            active_override=self._jev_gate_override(lane, "diff_risk"),
        )
        write_json(fdir / "gate4.json", gate4.to_dict())
        self._clear_stale_stage_progress(fdir)
        self.ledger.finish_open_agent_tasks(lane.lane_id, stage=from_stage, status="completed", outcome=reason)
        if gate4.decision.get("needs_adversarial_review"):
            audit_task = self.ledger.start_agent_task(
                lane_id=lane.lane_id,
                role="adversarial",
                stage="review",
                action="cold_audit",
                attempt=lane.repair_rounds + 1,
                model=MODEL_BRAIN,
            )
            run_adversarial_review(wt, model=MODEL_BRAIN, effort="high", dry_run=self.dry_run)
            if not self.dry_run and (fdir / "adversarial.usage.json").is_file():
                u_doc = read_json(fdir / "adversarial.usage.json") or {}
                if isinstance(u_doc.get("usage"), Mapping):
                    self._record_cold_audit_token_usage(
                        lane.lane_id,
                        role="adversarial",
                        model=str(u_doc.get("model") or MODEL_BRAIN),
                        session_id=str(u_doc.get("conversation_id") or f"adversarial:{sha[:12]}"),
                        usage=u_doc["usage"],
                        api_calls=int(u_doc.get("api_calls") or 1),
                    )
            self.ledger.finish_agent_task(audit_task.id, status="completed", outcome="audit_written")
        lane = self.ledger.update_lane(
            lane.lane_id,
            stage="review",
            status="RUN",
            last_candidate_sha=sha,
            blocker_summary=None,
        )
        self.ledger.record_event(
            "stage_transition",
            {
                "from_stage": from_stage,
                "to_stage": "review",
                "status": "RUN",
                "candidate_sha256": sha,
                "adversarial_review": bool(gate4.decision.get("needs_adversarial_review")),
                "reason": reason,
            },
            lane_id=lane.lane_id,
        )
        brain_upgrade_pending = bool((lane.pipeline_meta or {}).get("brain_upgrade_pending"))
        rotated_brain = False
        if (lane.repair_rounds >= ROTATE_AFTER_ROUND or brain_upgrade_pending) and lane.brain_pane:
            lane, rotated_brain = self._rotate_pane(lane, "brain", allow_bootstrap_incomplete=True)
            if brain_upgrade_pending:
                meta = dict(lane.pipeline_meta or {})
                meta.pop("brain_upgrade_pending", None)
                lane = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
        self.ledger.start_agent_task(
            lane_id=lane.lane_id,
            role="brain",
            stage="review",
            action="review",
            attempt=lane.repair_rounds + 1,
            model=self._lane_brain_model(lane),
            pane_id=lane.brain_pane,
        )
        if lane.brain_pane:
            brain_prompt = resolve_prompt_path(self.prompts_dir, "brain.md", prompt_variant=lane.prompt_variant)
            prompt = (
                f"Load {brain_prompt}. Read {_review_nudge_files(fdir)} review"
                if rotated_brain
                else f"{_review_nudge_files(fdir)} review"
            )
            self._prompt_pane(
                lane,
                role="brain",
                prompt=prompt,
                wait_ready=rotated_brain,
            )
            lane = self.ledger.get_lane(lane.lane_id) or lane
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        return lane, True

    def _inspect_wiki_lock(
        self,
        *,
        wall_now: float | None = None,
        stale_after: float | None = None,
    ) -> dict[str, Any] | None:
        lock = self.ledger.lock_status("wiki")
        if not lock:
            return None
        now = time.time() if wall_now is None else wall_now
        threshold = self._wiki_lock_stale_threshold() if stale_after is None else stale_after
        holder = str(lock.get("holder") or "")
        acquired_at = float(lock.get("acquired_at") or now)
        age_seconds = max(0.0, now - acquired_at)
        holder_lane = self.ledger.get_lane(holder) if holder else None
        if holder_lane is not None:
            if (
                holder_lane.status in ("DONE", "CLEANED", "CANCELLED")
                or holder_lane.stage != "closeout"
                or not Path(holder_lane.worktree_path).exists()
            ):
                state = "orphaned"
                reason = (
                    f"wiki lock held by {holder} (lane {holder_lane.stage}/{holder_lane.status}, "
                    f"age {int(age_seconds)}s)"
                )
            elif age_seconds >= threshold:
                state = "stale"
                reason = f"wiki lock held by {holder} in closeout for {int(age_seconds)}s (>= {int(threshold)}s)"
            else:
                state = "active"
                reason = f"wiki lock held by {holder} in closeout ({int(age_seconds)}s)"
        else:
            if age_seconds >= threshold:
                state = "stale_external"
                reason = f"wiki lock held by external holder {holder} for {int(age_seconds)}s (>= {int(threshold)}s)"
            else:
                state = "active_external"
                reason = f"wiki lock held by external holder {holder} ({int(age_seconds)}s)"
        return {
            "holder": holder,
            "acquired_at": acquired_at,
            "age_seconds": age_seconds,
            "state": state,
            "reason": reason,
        }

    def _track_lane_idle_seconds(
        self,
        lane: LaneRecord,
        *,
        statuses: dict[str, str],
        mono_now: float | None = None,
    ) -> tuple[float | None, bool, bool]:
        now = time.monotonic() if mono_now is None else mono_now
        pane_sts = [
            statuses[pid]
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid and pid in statuses
        ]
        has_blocked_pane = any(st == "blocked" for st in pane_sts)
        all_idle = bool(pane_sts) and all(st in ("idle", "done") for st in pane_sts)
        if lane.status != "RUN" or not all_idle or has_blocked_pane:
            self._lane_idle_since.pop(lane.lane_id, None)
            return None, all_idle, has_blocked_pane
        prev_idle = self._lane_idle_since.get(lane.lane_id)
        if prev_idle is not None and prev_idle[0] == lane.updated_at:
            return max(0.0, now - prev_idle[1]), True, False
        self._lane_idle_since[lane.lane_id] = (lane.updated_at, now)
        return 0.0, True, False

    @staticmethod
    def _clear_stale_stage_progress(fdir: Path) -> None:
        prog_path = fdir / "progress.json"
        if not prog_path.is_file():
            return
        raw = read_json(prog_path)
        if isinstance(raw, dict) and raw.get("log_path"):
            return
        prog_path.unlink(missing_ok=True)

    def _maybe_handle_progress_stall(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
        wall_now: float | None = None,
    ) -> LaneRecord:
        if lane.status != "RUN" or lane.stage not in ("plan", "implement", "review", "deliver", "closeout"):
            return lane
        now = time.time() if wall_now is None else wall_now
        progress = resolve_lane_progress(fdir.parent, lane_id=lane.lane_id)
        if progress is None or not progress.is_stalled(now=now):
            self._lane_progress_extensions.pop(lane.lane_id, None)
            return lane
        ext_entry = self._lane_progress_extensions.get(lane.lane_id)
        if ext_entry is not None and ext_entry[0] == progress.updated_at:
            if now < ext_entry[2]:
                return lane
            extensions_used = ext_entry[1]
        else:
            extensions_used = 0
        age_seconds = progress.age_seconds(now=now)
        repeat_error_count = max(lane.repair_rounds, max(lane.finding_counts.values(), default=0), progress.failed)
        gate2 = self.jev.gate2_watchdog(
            lane_id=lane.lane_id,
            window_ms=int(progress.heartbeat_ttl_s * 1000),
            output_events=0,
            file_changes=0,
            repeat_error_count=repeat_error_count,
            last_progress_ms_ago=int(age_seconds * 1000),
            extensions_used=extensions_used,
            active_override=self._jev_gate_override(lane, "watchdog"),
        )
        action = str(gate2.decision.get("action") or "escalate")
        reason = str(gate2.decision.get("reason") or "watchdog")
        self.ledger.record_event(
            "watchdog_decision",
            {
                "kind": "progress_stall",
                "stage": lane.stage,
                "heartbeat_age_seconds": round(age_seconds, 1),
                "heartbeat_ttl_s": progress.heartbeat_ttl_s,
                "extensions_used": extensions_used,
                "decision": gate2.decision,
                "active": gate2.active,
                "progress": progress.to_dict(now=now),
            },
            lane_id=lane.lane_id,
        )
        if action == "extend":
            self._lane_progress_extensions[lane.lane_id] = (
                progress.updated_at,
                extensions_used + 1,
                now + max(30.0, progress.heartbeat_ttl_s),
            )
            return lane
        notify_user = action == "escalate" and reason == "extension_limit"
        new_status = "NEEDS_USER" if notify_user else "NEEDS_CEO"
        wake_key = f"progress_stall:{lane.stage}:{int(progress.updated_at)}"
        active_pane = (
            _agent_name("build", lane.lane_id)
            if lane.stage in ("implement", "deliver")
            else _agent_name("brain", lane.lane_id)
        )
        prog_brief = progress.compact_summary(48, now=now)
        summary = f"Progress stalled in {lane.stage} ({int(age_seconds)}s quiet; {prog_brief})"
        self.ledger.finish_open_agent_tasks(lane.lane_id, status="blocked", outcome="stale_idle")
        lane = self.ledger.update_lane(
            lane.lane_id,
            status=new_status,
            blocker_summary=summary,
            failure_category="stale_idle",
        )
        self._collect_lane_tokens_best_effort(lane)
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        self._lane_progress_extensions.pop(lane.lane_id, None)
        packet = {
            "event": "STALE",
            "reason": "progress_stall",
            "lane_id": lane.lane_id,
            "stage": lane.stage,
            "heartbeat_age_seconds": int(age_seconds),
            "heartbeat_ttl_s": int(progress.heartbeat_ttl_s),
            "active_pane": active_pane,
            "watchdog_action": action,
            "watchdog_reason": reason,
            "failure": summary,
            "progress": progress.to_dict(now=now),
            "worktree_path": lane.worktree_path,
            "needs_human": notify_user,
        }
        self._wake_ceo(lane, wake_key, packet, notify_user=notify_user)
        return self.ledger.get_lane(lane.lane_id) or lane

    def _maybe_handle_stale_idle(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
    ) -> LaneRecord:
        if lane.status != "RUN" or lane.stage not in ("plan", "implement", "review", "deliver", "closeout"):
            return lane
        stale_after = self._stale_idle_threshold()
        idle_seconds, _all_idle, _has_blocked = self._track_lane_idle_seconds(lane, statuses=statuses)
        if idle_seconds is None or idle_seconds < stale_after:
            return self._maybe_handle_progress_stall(lane, fdir=fdir, statuses=statuses)
        ext_entry = self._lane_watchdog_extensions.get(lane.lane_id)
        extensions_used = ext_entry[1] if ext_entry is not None and ext_entry[0] == lane.updated_at else 0
        repeat_error_count = max(lane.repair_rounds, max(lane.finding_counts.values(), default=0))
        gate2 = self.jev.gate2_watchdog(
            lane_id=lane.lane_id,
            window_ms=int(stale_after * 1000),
            output_events=0,
            file_changes=0,
            repeat_error_count=repeat_error_count,
            last_progress_ms_ago=int(idle_seconds * 1000),
            extensions_used=extensions_used,
            active_override=self._jev_gate_override(lane, "watchdog"),
        )
        action = str(gate2.decision.get("action") or "escalate")
        reason = str(gate2.decision.get("reason") or "watchdog")
        self.ledger.record_event(
            "watchdog_decision",
            {
                "stage": lane.stage,
                "idle_seconds": idle_seconds,
                "extensions_used": extensions_used,
                "decision": gate2.decision,
                "active": gate2.active,
                "lane_updated_at": lane.updated_at,
            },
            lane_id=lane.lane_id,
        )
        if action == "extend":
            self._lane_watchdog_extensions[lane.lane_id] = (lane.updated_at, extensions_used + 1)
            self._lane_idle_since[lane.lane_id] = (lane.updated_at, time.monotonic())
            return lane
        notify_user = action == "escalate" and reason == "extension_limit"
        new_status = "NEEDS_USER" if notify_user else "NEEDS_CEO"
        wake_key = f"stale:{lane.stage}:{int(lane.updated_at * 1000)}"
        active_pane = (
            _agent_name("build", lane.lane_id)
            if lane.stage in ("implement", "deliver")
            else _agent_name("brain", lane.lane_id)
        )
        summary = f"Stale in {lane.stage} ({int(idle_seconds)}s idle; watchdog={action}:{reason})"
        if lane.blocker_summary and not lane.blocker_summary.startswith("Stale in "):
            summary = f"{summary} | {lane.blocker_summary}"
        self.ledger.finish_open_agent_tasks(lane.lane_id, status="blocked", outcome="stale_idle")
        lane = self.ledger.update_lane(
            lane.lane_id,
            status=new_status,
            blocker_summary=summary,
            failure_category="stale_idle",
        )
        self._collect_lane_tokens_best_effort(lane)
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        packet = {
            "event": "STALE",
            "lane_id": lane.lane_id,
            "stage": lane.stage,
            "idle_seconds": int(idle_seconds),
            "active_pane": active_pane,
            "watchdog_action": action,
            "watchdog_reason": reason,
            "failure": summary,
            "worktree_path": lane.worktree_path,
            "needs_human": notify_user,
        }
        self._wake_ceo(lane, wake_key, packet, notify_user=notify_user)
        return self.ledger.get_lane(lane.lane_id) or lane

    @staticmethod
    def _intake_idle_grace_seconds() -> float:
        raw = os.environ.get("FACTORY_INTAKE_IDLE_GRACE_SECONDS", "").strip()
        if raw:
            try:
                val = float(raw)
                if val >= 0:
                    return val
            except ValueError:
                pass
        return INTAKE_IDLE_GRACE_SECONDS

    @staticmethod
    def _intake_pane_id(lane: LaneRecord) -> str | None:
        return lane.orch_pane or lane.brain_pane

    @staticmethod
    def _read_intake_questions(fdir: Path) -> tuple[dict[str, Any] | None, str]:
        data = read_json(fdir / "intake_questions.json")
        if not isinstance(data, dict):
            return None, _GENERIC_INTAKE_SUMMARY
        summary = str(data.get("summary") or "").strip()
        if not summary:
            questions = data.get("questions")
            if isinstance(questions, list):
                items = [str(q).strip() for q in questions if str(q).strip()]
                if items:
                    summary = "; ".join(items)
        if not summary:
            summary = _GENERIC_INTAKE_SUMMARY
        return data, summary[:240]

    def _clear_intake_tracking(self, lane_id: str) -> None:
        self._lane_intake_seen_working.discard(lane_id)
        self._lane_plan_brain_seen_working.discard(lane_id)
        self._lane_intake_idle_since.pop(lane_id, None)
        self._lane_last_intake_status.pop(lane_id, None)

    def _expected_pane_model(self, lane: LaneRecord, role: str) -> str:
        if role == "orch":
            return MODEL_ORCHESTRATOR
        if role == "brain":
            return self._lane_brain_model(lane)
        return str(lane.builder_model or MODEL_BUILDER_DEFAULT)

    def _pane_agy_bootstrap_status(
        self,
        pane_id: str | None,
        *,
        expected_model: str | None = None,
    ) -> dict[str, Any]:
        default_ready = {
            "ready": True,
            "experiments_refreshed": True,
            "model_propagated": True,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "not_requested",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "model_flag_network_induced": False,
            "network_timeouts": 0,
            "eligibility_errors": 0,
            "log_readable": False,
            "shared_log": False,
        }
        if not pane_id or self.dry_run:
            return default_ready
        fn = getattr(self.herdr, "agy_bootstrap_status", None)
        if callable(fn):
            try:
                if expected_model is not None:
                    try:
                        res = fn(pane_id, require_model=True, expected_model=expected_model)
                    except TypeError:
                        res = fn(pane_id, require_model=True)
                else:
                    res = fn(pane_id, require_model=True)
                if isinstance(res, dict):
                    merged = {**default_ready, **res}
                    if (
                        expected_model
                        and merged.get("propagated_model_label")
                        and not agy_model_matches_label(expected_model, str(merged.get("propagated_model_label")))
                    ):
                        merged["model_mismatch"] = True
                        merged["ready"] = False
                    return merged
            except Exception:
                return default_ready
        ready = self._is_pane_agy_bootstrap_ready(pane_id, expected_model=expected_model)
        return {**default_ready, "ready": ready}

    def _is_pane_agy_bootstrap_ready(
        self,
        pane_id: str | None,
        *,
        expected_model: str | None = None,
    ) -> bool:
        if not pane_id or self.dry_run:
            return True
        fn = getattr(self.herdr, "is_agy_bootstrap_ready", None)
        if not callable(fn):
            return True
        try:
            if expected_model is not None:
                try:
                    return bool(fn(pane_id, require_model=True, expected_model=expected_model))
                except TypeError:
                    return bool(fn(pane_id, require_model=True))
            return bool(fn(pane_id, require_model=True))
        except Exception:
            return True

    def _ensure_pane_bootstrap_ready_for_prompt(
        self,
        lane: LaneRecord,
        role: str,
        *,
        statuses: dict[str, str] | None = None,
    ) -> tuple[LaneRecord, bool]:
        """Rotate an unhydrated or wrong-model AGY pane before sending a prompt into it."""
        if self.dry_run or role not in ("orch", "brain", "build"):
            return lane, True
        pane_id = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
        if not pane_id:
            return lane, True
        expected_model = self._expected_pane_model(lane, role)
        st = self._pane_agy_bootstrap_status(pane_id, expected_model=expected_model)
        if st.get("ready") or not st.get("log_readable"):
            return lane, True
        meta = dict(lane.pipeline_meta or {})
        rot_map = dict(meta.get("preprompt_bootstrap_rotations") or {})
        rot_key = f"{lane.stage}:{role}"
        max_rotations = self._env_int("FACTORY_PREPROMPT_BOOTSTRAP_MAX_ROTATIONS", 2, minimum=1)
        used = int(rot_map.get(rot_key) or 0)
        if used >= max_rotations:
            return lane, False
        retry_delay_s = self._env_float(
            "FACTORY_PREPROMPT_BOOTSTRAP_RETRY_DELAY_SECONDS",
            PREPROMPT_BOOTSTRAP_RETRY_DELAY_SECONDS,
            minimum=0.0,
        )
        rotated_lane = lane
        cur_pane = pane_id
        cur_st = st
        last_unhealthy_st = st
        new_pane: str | None = None
        new_ready = False
        attempts_in_call = 0
        while used < max_rotations:
            if attempts_in_call > 0 and retry_delay_s > 0.0:
                time.sleep(retry_delay_s)
            rotated_lane, ok = self._rotate_pane(rotated_lane, role, allow_bootstrap_incomplete=True)
            used += 1
            attempts_in_call += 1
            rot_map[rot_key] = used
            meta = dict(rotated_lane.pipeline_meta or {})
            meta["preprompt_bootstrap_rotations"] = rot_map
            rotated_lane = self.ledger.update_lane(rotated_lane.lane_id, pipeline_meta=meta)
            new_pane = (
                rotated_lane.build_pane
                if role == "build"
                else (rotated_lane.brain_pane if role == "brain" else rotated_lane.orch_pane)
            )
            self.ledger.record_event(
                "pane_bootstrap_preprompt_rotate",
                {
                    "role": role,
                    "stage": lane.stage,
                    "old_pane": cur_pane,
                    "new_pane": new_pane,
                    "attempt": used,
                    "rotated_ok": ok,
                    "expected_model": expected_model,
                    "propagated_model_label": cur_st.get("propagated_model_label"),
                    "model_mismatch": bool(cur_st.get("model_mismatch")),
                    "model_permanently_failed": bool(cur_st.get("model_permanently_failed")),
                    "model_propagated": bool(cur_st.get("model_propagated")),
                    "experiments_refreshed": bool(cur_st.get("experiments_refreshed")),
                    "auto_mode": cur_st.get("auto_mode"),
                },
                lane_id=lane.lane_id,
            )
            if statuses is not None and new_pane and ok:
                statuses[new_pane] = "idle"
            if not ok:
                new_ready = False
                break
            if not new_pane:
                new_ready = True
                break
            new_st = self._pane_agy_bootstrap_status(new_pane, expected_model=expected_model)
            new_ready = bool(new_st.get("ready")) and self._is_pane_agy_bootstrap_ready(
                new_pane, expected_model=expected_model
            )
            if new_ready:
                break
            if not new_st.get("ready"):
                cur_st = new_st
                last_unhealthy_st = new_st
                cur_pane = new_pane
        if new_ready:
            self._resolve_agy_startup_errors(
                rotated_lane.lane_id,
                role=role,
                resolved_by="preprompt_rotate",
            )
        self._record_agy_startup_error(
            rotated_lane,
            role=role,
            pane_id=pane_id,
            error_kind=self._classify_bootstrap_error_kind(last_unhealthy_st),
            status_dict=last_unhealthy_st,
            expected_model=expected_model,
            recovered=bool(new_ready),
            attempts=used,
            meta={"source": "preprompt_rotate", "new_pane": new_pane or ""},
        )
        return rotated_lane, new_ready

    def _handle_startup_auto_mode_missing(
        self,
        lane: LaneRecord,
        *,
        role: str,
        pane_id: str,
        meta: dict[str, Any],
        statuses: dict[str, str],
    ) -> LaneRecord | None:
        expected_model = self._expected_pane_model(lane, role)
        st = self._pane_agy_bootstrap_status(pane_id, expected_model=expected_model)
        key = (lane.lane_id, pane_id)
        is_auto_mode_missing = bool(st.get("experiments_refreshed") and st.get("auto_mode") == "missing")
        is_model_mismatch = bool(st.get("log_readable") and st.get("model_mismatch"))
        is_model_perm_failed = bool(st.get("log_readable") and st.get("model_permanently_failed"))
        is_bootstrap_stalled = bool(st.get("log_readable") and not st.get("ready"))

        if not (is_auto_mode_missing or is_model_mismatch or is_model_perm_failed or is_bootstrap_stalled):
            self._startup_auto_mode_missing_since.pop(key, None)
            self._startup_bootstrap_unhealthy_since.pop(key, None)
            return None

        if is_auto_mode_missing and not (is_model_mismatch or is_model_perm_failed):
            self._startup_bootstrap_unhealthy_since.pop(key, None)
            grace_s = self._env_float(
                "FACTORY_AGY_AUTO_MODE_GRACE_SECONDS",
                STARTUP_AUTO_MODE_GRACE_SECONDS,
                minimum=0.0,
            )
            first_seen = self._startup_auto_mode_missing_since.setdefault(key, time.monotonic())
            if (time.monotonic() - first_seen) < grace_s:
                return None
            self._startup_auto_mode_missing_since.pop(key, None)
            target_name = _agent_name(role, lane.lane_id)
            max_restarts = self._env_int(
                "FACTORY_STARTUP_AUTO_MODE_MAX_RESTARTS",
                STARTUP_AUTO_MODE_MAX_RESTARTS,
                minimum=1,
            )
            restarts = int(meta.get("startup_auto_mode_restarts") or 0)
            if restarts >= max_restarts:
                msg = (
                    f"AGY --mode auto did not activate on {target_name} "
                    f"(SetCycleMode called: auto missing) after {restarts} restart(s)"
                )[:240]
                meta.pop("startup_bootstrap_pending", None)
                meta.pop("startup_intake_pending", None)
                updated = self.ledger.update_lane(
                    lane.lane_id,
                    status="NEEDS_USER",
                    blocker_summary=msg,
                    failure_category="startup_blocked",
                    pipeline_meta=meta,
                )
                self.ledger.record_event(
                    "startup_auto_mode_failed",
                    {
                        "role": role,
                        "pane_id": pane_id,
                        "target": target_name,
                        "restarts": restarts,
                        "ccpa_fallback": bool(st.get("ccpa_fallback")),
                    },
                    lane_id=lane.lane_id,
                )
                self._record_agy_startup_error(
                    updated,
                    role=role,
                    pane_id=pane_id,
                    error_kind="auto_mode_missing",
                    status_dict=st,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=restarts + 1,
                    excerpt=str(st.get("excerpt") or msg)[:500],
                    meta={"source": "startup_auto_mode_failed", "target": target_name},
                )
                self.ledger.open_alert(
                    f"AGY auto mode inactive: {lane.lane_id}",
                    body=msg,
                    lane_id=lane.lane_id,
                    source="startup_blocked",
                    sound="error",
                )
                self._wake_ceo(
                    updated,
                    f"startup_auto_mode:{lane.lane_id}:{restarts}",
                    {
                        "event": "BLOCKED",
                        "lane_id": lane.lane_id,
                        "stage": updated.stage,
                        "reason": msg,
                    },
                )
                try:
                    self._publish_sidebar_stats(agent_statuses=statuses)
                except Exception:
                    pass
                return updated
            rotated_lane, ok = self._rotate_pane(lane, role, allow_bootstrap_incomplete=True)
            meta["startup_auto_mode_restarts"] = restarts + 1
            meta["startup_auto_mode_last_at"] = time.time()
            meta["startup_intake_pending"] = True
            meta["startup_bootstrap_pending"] = True
            blocked_panes = [str(n) for n in (meta.get("startup_blocked_panes") or []) if n]
            if target_name not in blocked_panes:
                blocked_panes.append(target_name)
            meta["startup_blocked_panes"] = blocked_panes
            if not ok:
                updated = self.ledger.update_lane(rotated_lane.lane_id, pipeline_meta=meta)
                self.ledger.record_event(
                    "startup_auto_mode_restart_failed",
                    {
                        "role": role,
                        "pane_id": pane_id,
                        "target": target_name,
                        "attempt": restarts + 1,
                        "ccpa_fallback": bool(st.get("ccpa_fallback")),
                    },
                    lane_id=lane.lane_id,
                )
                self._record_agy_startup_error(
                    updated,
                    role=role,
                    pane_id=pane_id,
                    error_kind="auto_mode_missing",
                    status_dict=st,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=restarts + 1,
                    meta={"source": "startup_auto_mode_restart_failed", "target": target_name},
                )
                return updated
            new_pane = (
                rotated_lane.build_pane
                if role == "build"
                else (rotated_lane.brain_pane if role == "brain" else rotated_lane.orch_pane)
            )
            msg = f"Restarted {target_name} because AGY --mode auto did not activate; waiting for bootstrap"[:240]
            updated = self.ledger.update_lane(
                rotated_lane.lane_id,
                status="RUN",
                blocker_summary=msg,
                failure_category=None,
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "startup_auto_mode_restart",
                {
                    "role": role,
                    "old_pane": pane_id,
                    "new_pane": new_pane,
                    "target": target_name,
                    "attempt": restarts + 1,
                    "ccpa_fallback": bool(st.get("ccpa_fallback")),
                },
                lane_id=lane.lane_id,
            )
            self._resolve_agy_startup_errors(
                updated.lane_id,
                role=role,
                resolved_by="startup_auto_mode_restart",
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id,
                error_kind="auto_mode_missing",
                status_dict=st,
                expected_model=expected_model,
                recovered=True,
                attempts=restarts + 1,
                meta={"source": "startup_auto_mode_restart", "new_pane": new_pane or "", "target": target_name},
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated

        self._startup_auto_mode_missing_since.pop(key, None)
        reason_code = self._classify_bootstrap_error_kind(st, default="bootstrap_stalled")
        if is_model_mismatch or is_model_perm_failed:
            grace_s = self._env_float(
                "FACTORY_AGY_MODEL_FAILURE_GRACE_SECONDS",
                STARTUP_MODEL_FAILURE_GRACE_SECONDS,
                minimum=0.0,
            )
        else:
            grace_s = self._env_float(
                "FACTORY_AGY_BOOTSTRAP_RESTART_GRACE_SECONDS",
                STARTUP_BOOTSTRAP_RESTART_GRACE_SECONDS,
                minimum=0.0,
            )
        first_seen = self._startup_bootstrap_unhealthy_since.setdefault(key, time.monotonic())
        if (time.monotonic() - first_seen) < grace_s:
            return None
        is_network_reason = reason_code in ("network_timeout", "eligibility_network_error")
        cooldown_s = self._env_float(
            "FACTORY_STARTUP_BOOTSTRAP_RESTART_COOLDOWN_SECONDS",
            STARTUP_BOOTSTRAP_RESTART_COOLDOWN_SECONDS,
            minimum=0.0,
        )
        restarts = int(meta.get("startup_bootstrap_restarts") or 0)
        effective_cooldown_s = cooldown_s * max(1, restarts) if is_network_reason else cooldown_s
        last_at = meta.get("startup_bootstrap_last_at")
        if (
            restarts > 0
            and isinstance(last_at, (int, float))
            and (time.time() - float(last_at)) < effective_cooldown_s
        ):
            return None
        self._startup_bootstrap_unhealthy_since.pop(key, None)
        target_name = _agent_name(role, lane.lane_id)
        if is_network_reason and not os.environ.get("FACTORY_STARTUP_BOOTSTRAP_MAX_RESTARTS", "").strip():
            max_restarts = self._env_int(
                "FACTORY_STARTUP_NETWORK_MAX_RESTARTS",
                STARTUP_NETWORK_MAX_RESTARTS,
                minimum=1,
            )
        else:
            max_restarts = self._env_int(
                "FACTORY_STARTUP_BOOTSTRAP_MAX_RESTARTS",
                STARTUP_BOOTSTRAP_MAX_RESTARTS,
                minimum=1,
            )
        if restarts >= max_restarts:
            detail_bits = [f"reason={reason_code}", f"expected={expected_model}"]
            if st.get("propagated_model_label"):
                detail_bits.append(f"got={st['propagated_model_label']}")
            if st.get("model_flag_failed"):
                detail_bits.append(f"model_flag_failed={st['model_flag_failed']}")
            if st.get("network_timeouts"):
                detail_bits.append(f"network_timeouts={st['network_timeouts']}")
            msg = (
                f"AGY model/experiment bootstrap failed on {target_name} "
                f"({', '.join(detail_bits)}) after {restarts} restart(s)"
            )[:240]
            meta.pop("startup_bootstrap_pending", None)
            meta.pop("startup_intake_pending", None)
            updated = self.ledger.update_lane(
                lane.lane_id,
                status="NEEDS_USER",
                blocker_summary=msg,
                failure_category="startup_blocked",
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "startup_bootstrap_failed",
                {
                    "role": role,
                    "pane_id": pane_id,
                    "target": target_name,
                    "reason": reason_code,
                    "expected_model": expected_model,
                    "propagated_model_label": st.get("propagated_model_label"),
                    "model_flag_failed": int(st.get("model_flag_failed") or 0),
                    "network_timeouts": int(st.get("network_timeouts") or 0),
                    "ccpa_fallback": bool(st.get("ccpa_fallback")),
                    "restarts": restarts,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id,
                error_kind=reason_code,
                status_dict=st,
                expected_model=expected_model,
                recovered=False,
                attempts=restarts + 1,
                excerpt=str(st.get("excerpt") or msg)[:500],
                meta={"source": "startup_bootstrap_failed", "target": target_name},
            )
            self.ledger.open_alert(
                f"AGY bootstrap failed: {lane.lane_id}",
                body=msg,
                lane_id=lane.lane_id,
                source="startup_blocked",
                sound="error",
            )
            self._wake_ceo(
                updated,
                f"startup_bootstrap:{lane.lane_id}:{restarts}",
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": updated.stage,
                    "reason": msg,
                },
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated

        rotated_lane, ok = self._rotate_pane(lane, role, allow_bootstrap_incomplete=True)
        meta["startup_bootstrap_restarts"] = restarts + 1
        meta["startup_bootstrap_last_at"] = time.time()
        meta["startup_intake_pending"] = True
        meta["startup_bootstrap_pending"] = True
        blocked_panes = [str(n) for n in (meta.get("startup_blocked_panes") or []) if n]
        if target_name not in blocked_panes:
            blocked_panes.append(target_name)
        meta["startup_blocked_panes"] = blocked_panes
        if not ok:
            updated = self.ledger.update_lane(rotated_lane.lane_id, pipeline_meta=meta)
            self.ledger.record_event(
                "startup_bootstrap_restart_failed",
                {
                    "role": role,
                    "pane_id": pane_id,
                    "target": target_name,
                    "reason": reason_code,
                    "expected_model": expected_model,
                    "attempt": restarts + 1,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id,
                error_kind=reason_code,
                status_dict=st,
                expected_model=expected_model,
                recovered=False,
                attempts=restarts + 1,
                meta={"source": "startup_bootstrap_restart_failed", "target": target_name},
            )
            return updated
        new_pane = (
            rotated_lane.build_pane
            if role == "build"
            else (rotated_lane.brain_pane if role == "brain" else rotated_lane.orch_pane)
        )
        msg = (
            f"Restarted {target_name} ({reason_code}, expected {expected_model}); waiting for AGY bootstrap"
        )[:240]
        updated = self.ledger.update_lane(
            rotated_lane.lane_id,
            status="RUN",
            blocker_summary=msg,
            failure_category=None,
            pipeline_meta=meta,
        )
        self.ledger.record_event(
            "startup_bootstrap_restart",
            {
                "role": role,
                "old_pane": pane_id,
                "new_pane": new_pane,
                "target": target_name,
                "reason": reason_code,
                "expected_model": expected_model,
                "propagated_model_label": st.get("propagated_model_label"),
                "model_flag_failed": int(st.get("model_flag_failed") or 0),
                "network_timeouts": int(st.get("network_timeouts") or 0),
                "ccpa_fallback": bool(st.get("ccpa_fallback")),
                "attempt": restarts + 1,
            },
            lane_id=lane.lane_id,
        )
        self._resolve_agy_startup_errors(
            updated.lane_id,
            role=role,
            resolved_by="startup_bootstrap_restart",
        )
        self._record_agy_startup_error(
            updated,
            role=role,
            pane_id=pane_id,
            error_kind=reason_code,
            status_dict=st,
            expected_model=expected_model,
            recovered=True,
            attempts=restarts + 1,
            meta={"source": "startup_bootstrap_restart", "new_pane": new_pane or "", "target": target_name},
        )
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    def _is_startup_blocked_pending_intake(self, lane: LaneRecord, fdir: Path) -> bool:
        if lane.stage != "plan" or (fdir / "plan.md").exists():
            return False
        if read_json(fdir / "blocker.json") is not None or self._read_intake_questions(fdir)[0] is not None:
            return False
        meta = lane.pipeline_meta or {}
        explicit_pending = bool(meta.get("startup_intake_pending"))
        if lane.status not in ("NEEDS_USER", "AWAIT_INTAKE") and not (explicit_pending and lane.status == "RUN"):
            return False
        if lane.lane_id in self._lane_intake_seen_working:
            return False
        durable_signal = (
            explicit_pending
            or lane.failure_category == "startup_blocked"
            or str(lane.blocker_summary or "").strip().lower().startswith("startup prompt")
        )
        if not durable_signal:
            return False
        if not explicit_pending:
            if any(t.stage == "plan" and t.action == "intake" for t in self.ledger.list_agent_tasks(lane_id=lane.lane_id)):
                return False
        return True

    def _maybe_recover_startup_blocked_lane(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
        intake_pane: str | None,
        intake_status: str | None,
        blocked_pane: bool,
        any_working_pane: bool,
    ) -> LaneRecord | None:
        if not self._is_startup_blocked_pending_intake(lane, fdir):
            return None
        if blocked_pane or any_working_pane or not intake_pane or intake_status not in ("idle", "done"):
            return None
        meta = dict(lane.pipeline_meta or {})
        intake_role = "orch" if intake_pane == lane.orch_pane else ("brain" if intake_pane == lane.brain_pane else "build")
        if not self._is_pane_agy_bootstrap_ready(intake_pane, expected_model=self._expected_pane_model(lane, intake_role)):
            restarted = self._handle_startup_auto_mode_missing(
                lane,
                role=intake_role,
                pane_id=intake_pane,
                meta=meta,
                statuses=statuses,
            )
            return restarted
        self._startup_auto_mode_missing_since.pop((lane.lane_id, intake_pane), None)
        self._startup_bootstrap_unhealthy_since.pop((lane.lane_id, intake_pane), None)
        pending_names = {str(n) for n in (meta.get("startup_blocked_panes") or []) if n}
        for role_prefix, pid in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane)):
            if pid and pid != intake_pane and _agent_name(role_prefix, lane.lane_id) in pending_names:
                if pid in statuses and statuses[pid] not in ("idle", "done"):
                    return None
                if not self._is_pane_agy_bootstrap_ready(pid, expected_model=self._expected_pane_model(lane, role_prefix)):
                    restarted = self._handle_startup_auto_mode_missing(
                        lane,
                        role=role_prefix,
                        pane_id=pid,
                        meta=meta,
                        statuses=statuses,
                    )
                    return restarted
                self._startup_auto_mode_missing_since.pop((lane.lane_id, pid), None)
                self._startup_bootstrap_unhealthy_since.pop((lane.lane_id, pid), None)
        max_attempts = self._env_int("FACTORY_STARTUP_RECOVERY_MAX_ATTEMPTS", STARTUP_RECOVERY_MAX_ATTEMPTS, minimum=1)
        cooldown_s = self._env_float("FACTORY_STARTUP_RECOVERY_COOLDOWN_SECONDS", STARTUP_RECOVERY_COOLDOWN_SECONDS, minimum=0.0)
        attempts = int(meta.get("startup_recovery_attempts") or 0)
        if attempts >= max_attempts:
            return None
        last_at = meta.get("startup_recovery_last_at")
        if attempts > 0 and isinstance(last_at, (int, float)) and (time.time() - float(last_at)) < cooldown_s:
            return None

        task_data = read_json(fdir / "task.json")
        if not isinstance(task_data, dict):
            task_data = {}
        lead_role = "orch" if (lane.orch_pane or lane.lane_count == 3) else "brain"
        lead_pane = lane.orch_pane if lead_role == "orch" else lane.brain_pane
        prompt_key = "orchestrator" if lead_role == "orch" else "brain"
        prompt_file = "orchestrator.md" if lead_role == "orch" else "brain.md"
        prompts_cfg = task_data.get("prompts") if isinstance(task_data.get("prompts"), dict) else {}
        prompt_path = str(prompts_cfg.get(prompt_key) or "") or str(
            resolve_prompt_path(self.prompts_dir, prompt_file, prompt_variant=lane.prompt_variant)
        )
        prompt_text = f"Load {prompt_path}. Read {fdir / 'task.json'} intake"
        lead_model = MODEL_ORCHESTRATOR if lead_role == "orch" else str(task_data.get("brain_model") or MODEL_BRAIN)
        target_name = _agent_name(lead_role, lane.lane_id)

        delivered = False
        err_msg: str | None = None
        try:
            res = self._prompt_pane(lane, role=lead_role, prompt=prompt_text, wait_ready=False)
            delivered = not (isinstance(res, dict) and (res.get("started") is False or bool(res.get("skipped"))))
            if not delivered:
                err_msg = str(res.get("reason") or "prompt_not_started") if isinstance(res, dict) else "prompt_not_started"
        except HerdrError as exc:
            err_msg = str(exc)
            if lead_pane:
                try:
                    fallback_res = self.herdr.agent_prompt(lead_pane, prompt_text, wait=False)
                    delivered = not (
                        isinstance(fallback_res, dict)
                        and (fallback_res.get("started") is False or bool(fallback_res.get("skipped")))
                    )
                    if delivered:
                        err_msg = None
                except Exception as fallback_exc:
                    err_msg = str(fallback_exc)
        except Exception as exc:
            err_msg = str(exc)

        if not delivered:
            meta["startup_recovery_attempts"] = attempts + 1
            meta["startup_recovery_last_at"] = time.time()
            updated = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
            self.ledger.record_event(
                "startup_blocked_recovery_failed",
                {
                    "previous_status": lane.status,
                    "stage": lane.stage,
                    "role": lead_role,
                    "pane_id": lead_pane,
                    "target": target_name,
                    "attempts": attempts + 1,
                    "error": err_msg or "delivery_failed",
                },
                lane_id=lane.lane_id,
            )
            return updated

        cleaned_meta, _ = _clear_startup_pending_meta(meta)
        prev_status = lane.status
        prev_wake = lane.last_ceo_wake_key or ""
        updates: dict[str, Any] = {
            "status": "RUN",
            "blocker_summary": None,
            "failure_category": None,
            "pipeline_meta": cleaned_meta,
            "ceo_wake_pending": 0,
            "ceo_wake_retries": 0,
        }
        if prev_wake.startswith(("block:", "stale:")):
            updates["last_ceo_wake_key"] = None
            updates["last_ceo_wake_at"] = None
        updated = self.ledger.update_lane(lane.lane_id, **updates)
        self._drop_ceo_inbox_lane(lane.lane_id)
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        self._clear_intake_tracking(lane.lane_id)
        if not any(t.stage == "plan" and t.action == "intake" for t in self.ledger.list_agent_tasks(lane_id=lane.lane_id)):
            self.ledger.start_agent_task(
                lane_id=lane.lane_id,
                role=lead_role,
                stage="plan",
                action="intake",
                model=lead_model,
                pane_id=lead_pane,
            )
        self._resolve_lane_alerts(lane.lane_id, resolved_by="startup_recovered")
        resolved_startup_errors = self._resolve_agy_startup_errors(
            lane.lane_id,
            error_kinds=_RECOVERABLE_STARTUP_ERROR_KINDS,
            resolved_by="startup_blocked_recovered",
        )
        self.ledger.record_event(
            "startup_blocked_recovered",
            {
                "previous_status": prev_status,
                "stage": lane.stage,
                "role": lead_role,
                "pane_id": lead_pane,
                "target": target_name,
                "attempts": attempts + 1,
                "recovered_panes": sorted(pending_names),
                "resolved_startup_errors": resolved_startup_errors,
            },
            lane_id=lane.lane_id,
        )
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    def _maybe_recover_startup_model_error_lane(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
        intake_pane: str | None,
        intake_status: str | None,
        blocked_pane: bool,
        any_working_pane: bool,
    ) -> LaneRecord | None:
        if lane.stage != "plan" or (fdir / "plan.md").exists():
            return None
        if lane.status not in ("RUN", "AWAIT_INTAKE"):
            return None
        if lane.lane_id in self._lane_plan_brain_seen_working:
            return None
        if any_working_pane or not intake_pane or str(intake_status or "").strip().lower() == "working":
            return None
        if blocked_pane and any(
            statuses.get(pid) == "blocked"
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid and pid != intake_pane
        ):
            return None
        if read_json(fdir / "blocker.json") is not None or self._read_intake_questions(fdir)[0] is not None:
            return None
        task_data = read_json(fdir / "task.json")
        if not isinstance(task_data, dict):
            task_data = {}
        raw_brief = task_data.get("clarified_brief")
        if bool(raw_brief.strip()) if isinstance(raw_brief, str) else bool(raw_brief):
            return None
        meta = dict(lane.pipeline_meta or {})
        max_attempts = self._env_int("FACTORY_STARTUP_RECOVERY_MAX_ATTEMPTS", STARTUP_RECOVERY_MAX_ATTEMPTS, minimum=1)
        cooldown_s = self._env_float("FACTORY_STARTUP_RECOVERY_COOLDOWN_SECONDS", STARTUP_RECOVERY_COOLDOWN_SECONDS, minimum=0.0)
        attempts = int(meta.get("startup_model_error_retries") or 0)
        last_at = meta.get("startup_model_error_last_at")
        if attempts > 0 and isinstance(last_at, (int, float)) and (time.time() - float(last_at)) < cooldown_s:
            return None
        norm_intake_status = str(intake_status or "").strip().lower()
        if norm_intake_status not in ("error", "blocked"):
            probe_key = (lane.lane_id, intake_pane, "startup_model_error")
            probe_interval = self._env_float(
                "FACTORY_AGY_TRANSIENT_ERROR_PROBE_SECONDS",
                AGY_TRANSIENT_ERROR_PROBE_SECONDS,
                minimum=0.0,
            )
            now_mono = time.monotonic()
            last_probe = self._pane_transient_error_last_probe.get(probe_key)
            if probe_interval > 0.0 and last_probe is not None and (now_mono - last_probe) < probe_interval:
                return None
            self._pane_transient_error_last_probe[probe_key] = now_mono
        try:
            recent = self.herdr.agent_read(intake_pane, lines=40)
        except Exception:
            recent = ""
        detected = _detect_pane_model_error(recent, pane_id=intake_pane)
        if detected is None:
            return None
        err_sig = str(detected["err_sig"])
        excerpt = str(detected["excerpt"])
        lead_role = "orch" if lane.orch_pane else "brain"
        lead_expected_model = self._expected_pane_model(lane, lead_role)
        target_name = _agent_name(lead_role, lane.lane_id)
        if attempts >= max_attempts:
            if str(meta.get("startup_model_error_exhausted_sig") or "") == err_sig:
                return None
            st_exhausted = self._pane_agy_bootstrap_status(intake_pane, expected_model=lead_expected_model)
            meta["startup_model_error_exhausted_sig"] = err_sig
            meta["startup_model_error_last_sig"] = err_sig
            meta["startup_model_error_last_at"] = time.time()
            msg = (
                f"AGY plan-model-not-specified error on {target_name} ({lane.stage}) "
                f"persisted after {attempts} recovery attempt(s)"
            )[:240]
            updated_ex = self.ledger.update_lane(
                lane.lane_id,
                status="NEEDS_USER",
                blocker_summary=msg,
                failure_category="agy_model_error",
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "startup_model_error_exhausted",
                {
                    "stage": lane.stage,
                    "role": lead_role,
                    "pane_id": intake_pane,
                    "target": target_name,
                    "attempts": attempts,
                    "err_sig": err_sig,
                    "excerpt": excerpt,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated_ex,
                role=lead_role,
                pane_id=intake_pane,
                error_kind="plan_model_not_specified",
                status_dict=st_exhausted,
                expected_model=lead_expected_model,
                recovered=False,
                attempts=attempts,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "startup_model_error_exhausted", "target": target_name},
            )
            self.ledger.open_alert(
                f"AGY model error persisted: {lane.lane_id}",
                body=msg,
                lane_id=lane.lane_id,
                source="agy_model_error",
                sound="error",
            )
            self._wake_ceo(
                updated_ex,
                f"agy_model:{lane.stage}:{err_sig}",
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "failure": msg,
                    "needs_human": True,
                },
                notify_user=True,
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated_ex
        if err_sig and meta.get("startup_model_error_last_sig") == err_sig:
            return None
        if not self._is_pane_agy_bootstrap_ready(intake_pane, expected_model=lead_expected_model):
            st = self._pane_agy_bootstrap_status(intake_pane, expected_model=lead_expected_model)
            if st.get("log_readable") and (
                st.get("model_permanently_failed")
                or st.get("model_mismatch")
                or int(st.get("eligibility_errors") or 0) > 0
            ):
                failed_pane = intake_pane
                rotated_lane, ok = self._rotate_pane(lane, lead_role, allow_bootstrap_incomplete=True)
                if not ok:
                    return None
                lane = rotated_lane
                intake_pane = lane.orch_pane if lead_role == "orch" else lane.brain_pane
                self._pane_transient_error_last_probe.pop((lane.lane_id, failed_pane, "startup_model_error"), None)
                if intake_pane:
                    self._pane_transient_error_last_probe.pop((lane.lane_id, intake_pane, "startup_model_error"), None)
                if not self._is_pane_agy_bootstrap_ready(intake_pane, expected_model=lead_expected_model):
                    meta = dict(lane.pipeline_meta or {})
                    meta["startup_intake_pending"] = True
                    meta["startup_bootstrap_pending"] = True
                    meta["startup_model_error_last_sig"] = err_sig
                    meta["startup_model_error_retries"] = attempts + 1
                    meta["startup_model_error_last_at"] = time.time()
                    updated_rot = self.ledger.update_lane(
                        lane.lane_id,
                        status="RUN",
                        blocker_summary=f"Rotated unhydrated {lead_role} pane after plan model error; waiting for bootstrap"[:240],
                        failure_category=None,
                        pipeline_meta=meta,
                    )
                    self._record_agy_startup_error(
                        updated_rot,
                        role=lead_role,
                        pane_id=failed_pane or "",
                        error_kind="plan_model_not_specified",
                        status_dict=st,
                        expected_model=lead_expected_model,
                        recovered=True,
                        attempts=attempts + 1,
                        err_sig=err_sig,
                        excerpt=excerpt,
                        meta={"source": "startup_model_error_rotate", "new_pane": intake_pane or ""},
                    )
                    return updated_rot
            else:
                return None

        lead_pane = lane.orch_pane if lead_role == "orch" else lane.brain_pane
        prompt_key = "orchestrator" if lead_role == "orch" else "brain"
        prompt_file = "orchestrator.md" if lead_role == "orch" else "brain.md"
        prompts_cfg = task_data.get("prompts") if isinstance(task_data.get("prompts"), dict) else {}
        prompt_path = str(prompts_cfg.get(prompt_key) or "") or str(
            resolve_prompt_path(self.prompts_dir, prompt_file, prompt_variant=lane.prompt_variant)
        )
        prompt_text = f"Load {prompt_path}. Read {fdir / 'task.json'} intake"
        target_name = _agent_name(lead_role, lane.lane_id)

        delivered = False
        err_msg: str | None = None
        try:
            res = self._prompt_pane(lane, role=lead_role, prompt=prompt_text, wait_ready=False)
            delivered = not (isinstance(res, dict) and (res.get("started") is False or bool(res.get("skipped"))))
            if not delivered:
                err_msg = str(res.get("reason") or "prompt_not_started") if isinstance(res, dict) else "prompt_not_started"
        except HerdrError as exc:
            err_msg = str(exc)
            if lead_pane:
                try:
                    fallback_res = self.herdr.agent_prompt(lead_pane, prompt_text, wait=False)
                    delivered = not (
                        isinstance(fallback_res, dict)
                        and (fallback_res.get("started") is False or bool(fallback_res.get("skipped")))
                    )
                    if delivered:
                        err_msg = None
                except Exception as fallback_exc:
                    err_msg = str(fallback_exc)
        except Exception as exc:
            err_msg = str(exc)

        lane = self.ledger.get_lane(lane.lane_id) or lane
        lead_pane = lane.orch_pane if lead_role == "orch" else lane.brain_pane
        meta = dict(lane.pipeline_meta or {})
        meta["startup_model_error_retries"] = attempts + 1
        meta["startup_model_error_last_at"] = time.time()
        if not delivered:
            updated = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
            self.ledger.record_event(
                "startup_model_error_recovery_failed",
                {
                    "previous_status": lane.status,
                    "stage": lane.stage,
                    "role": lead_role,
                    "pane_id": lead_pane,
                    "target": target_name,
                    "attempts": attempts + 1,
                    "error": err_msg or "delivery_failed",
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=lead_role,
                pane_id=lead_pane or "",
                error_kind="plan_model_not_specified",
                expected_model=lead_expected_model,
                recovered=False,
                attempts=attempts + 1,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "startup_model_error_recovery_failed", "error": err_msg or "delivery_failed"},
            )
            return updated

        cleaned_meta, _ = _clear_startup_pending_meta(meta)
        cleaned_meta["startup_model_error_retries"] = attempts + 1
        cleaned_meta["startup_model_error_last_at"] = meta["startup_model_error_last_at"]
        cleaned_meta["startup_model_error_last_sig"] = err_sig
        updated = self.ledger.update_lane(
            lane.lane_id,
            status="RUN",
            blocker_summary=None,
            failure_category=None,
            pipeline_meta=cleaned_meta,
        )
        self._lane_idle_since.pop(lane.lane_id, None)
        self._clear_intake_tracking(lane.lane_id)
        self._resolve_lane_alerts(lane.lane_id, resolved_by="startup_model_error_recovered")
        self.ledger.record_event(
            "startup_model_error_recovered",
            {
                "previous_status": lane.status,
                "stage": lane.stage,
                "role": lead_role,
                "pane_id": lead_pane,
                "target": target_name,
                "attempts": attempts + 1,
            },
            lane_id=lane.lane_id,
        )
        self._record_agy_startup_error(
            updated,
            role=lead_role,
            pane_id=lead_pane or "",
            error_kind="plan_model_not_specified",
            expected_model=lead_expected_model,
            recovered=True,
            attempts=attempts + 1,
            err_sig=err_sig,
            excerpt=excerpt,
            meta={"source": "startup_model_error_recovered"},
        )
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    def _maybe_recover_stage_pane_model_error(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
        any_working_pane: bool,
    ) -> LaneRecord | None:
        """Auto-rotate and re-prompt an implement/review/deliver/closeout pane that hit AGY plan-model-not-specified."""
        if self.dry_run or any_working_pane or lane.status not in ("RUN", "NEEDS_CEO", "BLOCKED_LANE"):
            return None
        if self._stage_artifact_ready_for_transition(lane, fdir):
            return None
        role = "build" if lane.stage in ("implement", "deliver") else "brain"
        pane_id = lane.build_pane if role == "build" else lane.brain_pane
        if not pane_id:
            return None
        pane_status = str(statuses.get(pane_id) or "").strip().lower()
        if pane_status == "working":
            return None
        if any(
            statuses.get(pid) == "blocked"
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid and pid != pane_id
        ):
            return None
        meta = dict(lane.pipeline_meta or {})
        max_attempts = self._env_int("FACTORY_STARTUP_RECOVERY_MAX_ATTEMPTS", STARTUP_RECOVERY_MAX_ATTEMPTS, minimum=1)
        cooldown_s = self._env_float(
            "FACTORY_STARTUP_RECOVERY_COOLDOWN_SECONDS",
            STARTUP_RECOVERY_COOLDOWN_SECONDS,
            minimum=0.0,
        )
        prev_stage = meta.get("stage_model_error_stage")
        if prev_stage is not None and prev_stage != lane.stage:
            attempts = 0
            last_at = None
            exhausted_sig = ""
            last_sig = ""
        else:
            attempts = int(meta.get("stage_model_error_retries") or 0)
            last_at = meta.get("stage_model_error_last_at")
            exhausted_sig = str(meta.get("stage_model_error_exhausted_sig") or "")
            last_sig = str(meta.get("stage_model_error_last_sig") or "")
        if attempts > 0 and isinstance(last_at, (int, float)) and (time.time() - float(last_at)) < cooldown_s:
            return None
        if pane_status not in ("error", "blocked"):
            probe_key = (lane.lane_id, pane_id, "stage_model_error")
            probe_interval = self._env_float(
                "FACTORY_AGY_TRANSIENT_ERROR_PROBE_SECONDS",
                AGY_TRANSIENT_ERROR_PROBE_SECONDS,
                minimum=0.0,
            )
            now_mono = time.monotonic()
            last_probe = self._pane_transient_error_last_probe.get(probe_key)
            if probe_interval > 0.0 and last_probe is not None and (now_mono - last_probe) < probe_interval:
                return None
            self._pane_transient_error_last_probe[probe_key] = now_mono
        try:
            recent = self.herdr.agent_read(pane_id, lines=40)
        except Exception:
            recent = ""
        detected = _detect_pane_model_error(recent, pane_id=pane_id)
        if detected is None:
            return None
        err_sig = str(detected["err_sig"])
        excerpt = str(detected["excerpt"])
        expected_model = self._expected_pane_model(lane, role)
        target_name = _agent_name(role, lane.lane_id)
        if attempts >= max_attempts:
            if exhausted_sig == err_sig:
                return None
            st_exhausted = self._pane_agy_bootstrap_status(pane_id, expected_model=expected_model)
            meta["stage_model_error_stage"] = lane.stage
            meta["stage_model_error_exhausted_sig"] = err_sig
            meta["stage_model_error_last_sig"] = err_sig
            meta["stage_model_error_last_at"] = time.time()
            msg = (
                f"AGY plan-model-not-specified error on {target_name} ({lane.stage}) "
                f"persisted after {attempts} recovery attempt(s)"
            )[:240]
            updated_ex = self.ledger.update_lane(
                lane.lane_id,
                status="NEEDS_CEO",
                blocker_summary=msg,
                failure_category="agy_model_error",
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "stage_model_error_exhausted",
                {
                    "stage": lane.stage,
                    "role": role,
                    "pane_id": pane_id,
                    "target": target_name,
                    "attempts": attempts,
                    "err_sig": err_sig,
                    "excerpt": excerpt,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated_ex,
                role=role,
                pane_id=pane_id,
                error_kind="plan_model_not_specified",
                status_dict=st_exhausted,
                expected_model=expected_model,
                recovered=False,
                attempts=attempts,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "stage_model_error_exhausted", "target": target_name},
            )
            self.ledger.open_alert(
                f"AGY model error persisted: {lane.lane_id}",
                body=msg,
                lane_id=lane.lane_id,
                source="agy_model_error",
                sound="error",
            )
            self._wake_ceo(
                updated_ex,
                f"agy_model:{lane.stage}:{err_sig}",
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "failure": msg,
                    "needs_human": False,
                },
                notify_user=False,
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated_ex
        if err_sig and last_sig == err_sig:
            return None
        rotated = False
        need_rotate = (
            not self._is_pane_agy_bootstrap_ready(pane_id, expected_model=expected_model)
            or attempts > 0
            or bool(detected.get("has_eligibility_error"))
        )
        if need_rotate:
            failed_stage_pane = pane_id
            stage_st = self._pane_agy_bootstrap_status(failed_stage_pane, expected_model=expected_model)
            rotated_lane, ok = self._rotate_pane(lane, role, allow_bootstrap_incomplete=True)
            if not ok:
                return None
            lane = rotated_lane
            pane_id = lane.build_pane if role == "build" else lane.brain_pane
            rotated = True
            self._pane_transient_error_last_probe.pop((lane.lane_id, failed_stage_pane, "stage_model_error"), None)
            if pane_id:
                self._pane_transient_error_last_probe.pop((lane.lane_id, pane_id, "stage_model_error"), None)
            if pane_id and not self._is_pane_agy_bootstrap_ready(pane_id, expected_model=expected_model):
                meta = dict(lane.pipeline_meta or {})
                meta["stage_model_error_stage"] = lane.stage
                meta["stage_model_error_retries"] = attempts + 1
                meta["stage_model_error_last_at"] = time.time()
                meta["stage_model_error_last_sig"] = err_sig
                updated_stage_rot = self.ledger.update_lane(
                    lane.lane_id,
                    status="RUN",
                    blocker_summary=f"Rotated unhydrated {role} pane after model error; waiting for AGY bootstrap"[:240],
                    failure_category=None,
                    pipeline_meta=meta,
                )
                self._record_agy_startup_error(
                    updated_stage_rot,
                    role=role,
                    pane_id=failed_stage_pane or "",
                    error_kind="plan_model_not_specified",
                    status_dict=stage_st,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=attempts + 1,
                    err_sig=err_sig,
                    excerpt=excerpt,
                    meta={"source": "stage_model_error_rotate", "new_pane": pane_id or ""},
                )
                return updated_stage_rot
        _nudge_target, prompt_text = self._resume_nudge(lane)
        if not prompt_text:
            return None
        res = self._prompt_pane(
            lane,
            role=role,
            prompt=prompt_text,
            wait_ready=False,
            skip_bootstrap_check=rotated,
        )
        lane = self.ledger.get_lane(lane.lane_id) or lane
        pane_id = lane.build_pane if role == "build" else lane.brain_pane
        delivered = not (isinstance(res, dict) and (res.get("started") is False or bool(res.get("skipped"))))
        meta = dict(lane.pipeline_meta or {})
        meta["stage_model_error_stage"] = lane.stage
        meta["stage_model_error_retries"] = attempts + 1
        meta["stage_model_error_last_at"] = time.time()
        if not delivered:
            updated = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
            self.ledger.record_event(
                "stage_model_error_recovery_failed",
                {
                    "stage": lane.stage,
                    "role": role,
                    "pane_id": pane_id,
                    "rotated": rotated,
                    "attempts": attempts + 1,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id or "",
                error_kind="plan_model_not_specified",
                expected_model=expected_model,
                recovered=False,
                attempts=attempts + 1,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "stage_model_error_recovery_failed", "rotated": rotated},
            )
            return updated
        meta["stage_model_error_last_sig"] = err_sig
        prev_wake = lane.last_ceo_wake_key or ""
        updates: dict[str, Any] = {
            "status": "RUN",
            "blocker_summary": None,
            "failure_category": None,
            "pipeline_meta": meta,
            "ceo_wake_pending": 0,
            "ceo_wake_retries": 0,
        }
        if prev_wake.startswith(("block:", "stale:", "agy_eligibility:", "agy_model:")):
            updates["last_ceo_wake_key"] = None
            updates["last_ceo_wake_at"] = None
        updated = self.ledger.update_lane(lane.lane_id, **updates)
        self._drop_ceo_inbox_lane(lane.lane_id)
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        self._resolve_lane_alerts(lane.lane_id, resolved_by="stage_model_error_recovered")
        self.ledger.record_event(
            "stage_model_error_recovered",
            {
                "stage": lane.stage,
                "role": role,
                "pane_id": pane_id,
                "rotated": rotated,
                "expected_model": expected_model,
                "attempts": attempts + 1,
            },
            lane_id=lane.lane_id,
        )
        self._record_agy_startup_error(
            updated,
            role=role,
            pane_id=pane_id or "",
            error_kind="plan_model_not_specified",
            expected_model=expected_model,
            recovered=True,
            attempts=attempts + 1,
            err_sig=err_sig,
            excerpt=excerpt,
            meta={"source": "stage_model_error_recovered", "rotated": rotated},
        )
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    @staticmethod
    def _is_delivery_awaiting_pr_review(lane: LaneRecord, fdir: Path) -> bool:
        if lane.stage != "deliver":
            return False
        delivery = read_json(fdir / "delivery.json")
        if not isinstance(delivery, dict):
            return False
        if str(delivery.get("status") or "").strip().lower() != "pr_ci_passed":
            return False
        last_sha = str(lane.last_candidate_sha or "").strip().lower()
        delivery_sha = str(delivery.get("candidate_sha256") or "").strip().lower()
        if delivery_sha and last_sha and delivery_sha != last_sha:
            return False
        if (fdir / "candidate.json").exists():
            cand_raw = read_json(fdir / "candidate.json")
            if isinstance(cand_raw, dict):
                cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
                if cand_sha and last_sha and cand_sha != last_sha:
                    return False
        return True

    def _stage_artifact_ready_for_transition(self, lane: LaneRecord, fdir: Path) -> bool:
        """Return True when the current stage already has an output artifact ready for normal transition."""
        if read_json(fdir / "blocker.json") is not None:
            return True
        if lane.stage == "plan":
            return (fdir / "plan.md").exists() or self._read_intake_questions(fdir)[0] is not None
        if lane.stage == "implement":
            cand_path = fdir / "candidate.json"
            if not cand_path.exists():
                return False
            cand_raw = read_json(cand_path) or {}
            checks = cand_raw.get("checks") if isinstance(cand_raw.get("checks"), list) else []
            checks_all_passed = bool(checks) and all(
                isinstance(c, dict) and c.get("exit_code") == 0 for c in checks
            )
            if (fdir / "checks_rejected.json").is_file() and not checks_all_passed:
                return False
            cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
            last_sha = (lane.last_candidate_sha or "").strip().lower()
            if not last_sha:
                return True
            if cand_sha and cand_sha != last_sha:
                return True
            prev_sub = read_json(fdir / "review_submission.json") or {}
            prev_sub_checks = str(prev_sub.get("checks_sha256") or "")
            checks_sha = _checks_digest(checks)
            if checks_all_passed and prev_sub_checks and checks_sha != prev_sub_checks:
                return True
            if (
                not prev_sub_checks
                and lane.repair_rounds > 0
                and cand_sha == last_sha
                and checks_all_passed
                and (fdir / "review.md").is_file()
            ):
                return True
            return False
        if lane.stage == "review":
            cand_raw = read_json(fdir / "candidate.json") or {}
            cand_sha = str(cand_raw.get("candidate_sha256") or "").strip().lower()
            last_sha = (lane.last_candidate_sha or "").strip().lower()
            if cand_sha and cand_sha != last_sha:
                return True
            verdict = parse_review(Path(lane.worktree_path))
            if verdict is not None and (not cand_sha or (verdict.candidate_sha256 or "").strip().lower() == cand_sha):
                return True
            return False
        if lane.stage == "deliver":
            delivery = read_json(fdir / "delivery.json")
            if isinstance(delivery, dict):
                delivery_sha = str(delivery.get("candidate_sha256") or "").strip().lower()
                last_sha = (lane.last_candidate_sha or "").strip().lower()
                if delivery_sha and last_sha and delivery_sha != last_sha:
                    return False
                d_status = str(delivery.get("status") or "").strip().lower()
                if d_status in ("delivered", "pr_open", "pr_ci_passed"):
                    return True
                if d_status in ("ci_failed", "ci_timeout") and not (fdir / "ci_failure.json").exists():
                    return True
            return False
        if lane.stage == "closeout":
            closeout = read_json(fdir / "closeout.json")
            return isinstance(closeout, dict) and closeout.get("status") in ("done", "skipped")
        return False

    def _maybe_recover_pane_eligibility_error(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        statuses: dict[str, str],
        any_working_pane: bool,
    ) -> LaneRecord | None:
        """Detect, persist, auto-retry, and respawn AGY panes stuck on Eligibility Check / loadCodeAssist errors."""
        if self.dry_run or any_working_pane:
            return None
        if lane.stage not in ("plan", "implement", "review", "deliver", "closeout"):
            return None
        allowed_statuses = ("RUN", "AWAIT_INTAKE") if lane.stage == "plan" else ("RUN", "NEEDS_CEO", "BLOCKED_LANE")
        if lane.status not in allowed_statuses:
            return None
        if self._stage_artifact_ready_for_transition(lane, fdir):
            return None

        task_data = read_json(fdir / "task.json")
        if not isinstance(task_data, dict):
            task_data = {}
        raw_brief = task_data.get("clarified_brief")
        has_clarified_brief = bool(raw_brief.strip()) if isinstance(raw_brief, str) else bool(raw_brief)

        if lane.stage == "plan":
            if lane.orch_pane and (has_clarified_brief or lane.lane_id in self._lane_plan_brain_seen_working):
                role = "brain"
                pane_id = lane.brain_pane
            elif lane.orch_pane:
                role = "orch"
                pane_id = lane.orch_pane
            else:
                role = "brain"
                pane_id = lane.brain_pane
        elif lane.stage in ("implement", "deliver"):
            role = "build"
            pane_id = lane.build_pane
        else:
            role = "brain"
            pane_id = lane.brain_pane

        if not pane_id:
            return None
        pane_status = str(statuses.get(pane_id) or "").strip().lower()
        if pane_status == "working":
            return None
        if any(
            statuses.get(pid) == "blocked"
            for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
            if pid and pid != pane_id
        ):
            return None

        probe_key = (lane.lane_id, pane_id)
        if pane_status not in ("error", "blocked"):
            probe_interval = self._env_float(
                "FACTORY_AGY_TRANSIENT_ERROR_PROBE_SECONDS",
                AGY_TRANSIENT_ERROR_PROBE_SECONDS,
                minimum=0.0,
            )
            now_mono = time.monotonic()
            last_probe = self._pane_transient_error_last_probe.get(probe_key)
            if probe_interval > 0.0 and last_probe is not None and (now_mono - last_probe) < probe_interval:
                return None
            self._pane_transient_error_last_probe[probe_key] = now_mono

        try:
            recent = self.herdr.agent_read(pane_id, lines=40)
        except Exception:
            recent = ""
        detected = _detect_pane_eligibility_error(recent, pane_id=pane_id)
        if detected is None:
            return None

        error_kind = str(detected["error_kind"])
        err_sig = str(detected["err_sig"])
        excerpt = str(detected["excerpt"])
        expected_model = self._expected_pane_model(lane, role)
        target_name = _agent_name(role, lane.lane_id)
        st = self._pane_agy_bootstrap_status(pane_id, expected_model=expected_model)
        st_for_log = dict(st)
        st_for_log["eligibility_errors"] = max(1, int(st.get("eligibility_errors") or 0))
        if error_kind == "eligibility_network_error":
            st_for_log["network_timeouts"] = max(1, int(st.get("network_timeouts") or 0))

        meta = dict(lane.pipeline_meta or {})
        if meta.get("agy_eligibility_error_stage") != lane.stage:
            attempts = 0
            last_at = None
            exhausted_sig = ""
        else:
            attempts = int(meta.get("agy_eligibility_error_retries") or 0)
            last_at = meta.get("agy_eligibility_error_last_at")
            exhausted_sig = str(meta.get("agy_eligibility_error_exhausted_sig") or "")

        if error_kind == "eligibility_permanent":
            if exhausted_sig == err_sig:
                return None
            meta["agy_eligibility_error_stage"] = lane.stage
            meta["agy_eligibility_error_exhausted_sig"] = err_sig
            meta["agy_eligibility_error_last_sig"] = err_sig
            meta["agy_eligibility_error_last_at"] = time.time()
            compact_excerpt = " ".join(excerpt.split())[:140]
            msg = f"AGY permanent eligibility failure on {target_name} ({lane.stage}): {compact_excerpt}"[:240]
            updated = self.ledger.update_lane(
                lane.lane_id,
                status="NEEDS_USER",
                blocker_summary=msg,
                failure_category="agy_eligibility_error",
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "agy_eligibility_error_permanent",
                {
                    "stage": lane.stage,
                    "role": role,
                    "pane_id": pane_id,
                    "target": target_name,
                    "err_sig": err_sig,
                    "excerpt": excerpt,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id,
                error_kind="eligibility_permanent",
                status_dict=st_for_log,
                expected_model=expected_model,
                recovered=False,
                attempts=1,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "pane_eligibility_permanent", "target": target_name},
            )
            self.ledger.open_alert(
                f"AGY eligibility error: {lane.lane_id}",
                body=msg,
                lane_id=lane.lane_id,
                source="agy_eligibility_error",
                sound="error",
            )
            self._wake_ceo(
                updated,
                f"agy_eligibility:{lane.stage}:{err_sig}",
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "failure": msg,
                    "needs_human": True,
                },
                notify_user=True,
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated

        max_attempts = self._env_int("FACTORY_AGY_ELIGIBILITY_MAX_ATTEMPTS", AGY_ELIGIBILITY_MAX_ATTEMPTS, minimum=1)
        cooldown_s = self._env_float(
            "FACTORY_AGY_ELIGIBILITY_COOLDOWN_SECONDS",
            AGY_ELIGIBILITY_COOLDOWN_SECONDS,
            minimum=0.0,
        )
        if attempts > 0 and isinstance(last_at, (int, float)) and (time.time() - float(last_at)) < cooldown_s:
            return None

        if attempts >= max_attempts:
            if exhausted_sig == err_sig:
                return None
            meta["agy_eligibility_error_stage"] = lane.stage
            meta["agy_eligibility_error_exhausted_sig"] = err_sig
            meta["agy_eligibility_error_last_sig"] = err_sig
            meta["agy_eligibility_error_last_at"] = time.time()
            notify_user = lane.stage == "plan"
            new_status = "NEEDS_USER" if notify_user else "NEEDS_CEO"
            msg = (
                f"AGY Eligibility Check / loadCodeAssist network error on {target_name} ({lane.stage}) "
                f"persisted after {attempts} recovery attempt(s)"
            )[:240]
            updated = self.ledger.update_lane(
                lane.lane_id,
                status=new_status,
                blocker_summary=msg,
                failure_category="agy_eligibility_error",
                pipeline_meta=meta,
            )
            self.ledger.record_event(
                "agy_eligibility_error_exhausted",
                {
                    "stage": lane.stage,
                    "role": role,
                    "pane_id": pane_id,
                    "target": target_name,
                    "attempts": attempts,
                    "err_sig": err_sig,
                    "excerpt": excerpt,
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated,
                role=role,
                pane_id=pane_id,
                error_kind="eligibility_network_error",
                status_dict=st_for_log,
                expected_model=expected_model,
                recovered=False,
                attempts=attempts,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={"source": "pane_eligibility_exhausted", "target": target_name},
            )
            self.ledger.open_alert(
                f"AGY eligibility EOF persisted: {lane.lane_id}",
                body=msg,
                lane_id=lane.lane_id,
                source="agy_eligibility_error",
                sound="error",
            )
            self._wake_ceo(
                updated,
                f"agy_eligibility:{lane.stage}:{err_sig}",
                {
                    "event": "BLOCKED",
                    "lane_id": lane.lane_id,
                    "stage": lane.stage,
                    "failure": msg,
                    "needs_human": notify_user,
                },
                notify_user=notify_user,
            )
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
            return updated

        is_plan_intake = lane.stage == "plan" and not (
            lane.orch_pane and (has_clarified_brief or lane.lane_id in self._lane_plan_brain_seen_working)
        )
        if is_plan_intake:
            prompt_key = "orchestrator" if role == "orch" else "brain"
            prompt_file = "orchestrator.md" if role == "orch" else "brain.md"
            prompts_cfg = task_data.get("prompts") if isinstance(task_data.get("prompts"), dict) else {}
            prompt_path = str(prompts_cfg.get(prompt_key) or "") or str(
                resolve_prompt_path(self.prompts_dir, prompt_file, prompt_variant=lane.prompt_variant)
            )
            prompt_text = f"Load {prompt_path}. Read {fdir / 'task.json'} intake"
        elif lane.stage == "plan":
            prompt_path = str(resolve_prompt_path(self.prompts_dir, "brain.md", prompt_variant=lane.prompt_variant))
            prompt_text = f"Load {prompt_path}. Read {fdir / 'task.json'} plan"
        else:
            _nudge_target, prompt_text = self._resume_nudge(lane)

        if not prompt_text:
            return None

        next_attempt = attempts + 1
        pane_ready = bool(st.get("ready")) or not bool(st.get("log_readable"))
        if next_attempt == 1 and pane_ready:
            action = "reprompt"
        elif next_attempt == 1 and not pane_ready:
            action = "rotate_cold"
        elif next_attempt == 2:
            action = "rotate_resume"
        else:
            action = "rotate_cold"

        failed_pane = pane_id
        rotated = False
        if action in ("rotate_resume", "rotate_cold"):
            rotated_lane, ok = self._rotate_pane(
                lane,
                role,
                allow_bootstrap_incomplete=True,
                preserve_session=(action == "rotate_resume"),
            )
            if not ok:
                meta["agy_eligibility_error_stage"] = lane.stage
                meta["agy_eligibility_error_retries"] = next_attempt
                meta["agy_eligibility_error_last_at"] = time.time()
                meta["agy_eligibility_error_last_sig"] = err_sig
                updated_fail = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
                self.ledger.record_event(
                    "agy_eligibility_error_recovery_failed",
                    {
                        "stage": lane.stage,
                        "role": role,
                        "pane_id": failed_pane,
                        "target": target_name,
                        "action": action,
                        "attempts": next_attempt,
                        "error": "pane_rotate_failed",
                    },
                    lane_id=lane.lane_id,
                )
                self._record_agy_startup_error(
                    updated_fail,
                    role=role,
                    pane_id=failed_pane,
                    error_kind="eligibility_network_error",
                    status_dict=st_for_log,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=next_attempt,
                    err_sig=err_sig,
                    excerpt=excerpt,
                    meta={"source": "pane_eligibility_rotate_failed", "action": action, "target": target_name},
                )
                return updated_fail
            lane = rotated_lane
            pane_id = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
            rotated = True
            self._pane_transient_error_last_probe.pop((lane.lane_id, failed_pane), None)
            if pane_id:
                self._pane_transient_error_last_probe.pop((lane.lane_id, pane_id), None)
            if pane_id and not self._is_pane_agy_bootstrap_ready(pane_id, expected_model=expected_model):
                meta = dict(lane.pipeline_meta or {})
                meta["agy_eligibility_error_stage"] = lane.stage
                meta["agy_eligibility_error_retries"] = next_attempt
                meta["agy_eligibility_error_last_at"] = time.time()
                meta["agy_eligibility_error_last_sig"] = err_sig
                if is_plan_intake:
                    meta["startup_intake_pending"] = True
                    meta["startup_bootstrap_pending"] = True
                updated_rot = self.ledger.update_lane(
                    lane.lane_id,
                    status="RUN",
                    blocker_summary=f"Respawned {target_name} ({action}) after AGY eligibility EOF; waiting for bootstrap"[:240],
                    failure_category=None,
                    pipeline_meta=meta,
                )
                self._record_agy_startup_error(
                    updated_rot,
                    role=role,
                    pane_id=failed_pane,
                    error_kind="eligibility_network_error",
                    status_dict=st_for_log,
                    expected_model=expected_model,
                    recovered=True,
                    attempts=next_attempt,
                    err_sig=err_sig,
                    excerpt=excerpt,
                    meta={"source": "pane_eligibility_rotate_pending", "action": action, "new_pane": pane_id},
                )
                return updated_rot

        delivered = False
        err_msg: str | None = None
        try:
            res = self._prompt_pane(
                lane,
                role=role,
                prompt=prompt_text,
                wait_ready=False,
                skip_bootstrap_check=rotated,
            )
            delivered = not (isinstance(res, dict) and (res.get("started") is False or bool(res.get("skipped"))))
            if not delivered:
                err_msg = str(res.get("reason") or "prompt_not_started") if isinstance(res, dict) else "prompt_not_started"
        except HerdrError as exc:
            err_msg = str(exc)
            if pane_id:
                try:
                    fallback_res = self.herdr.agent_prompt(pane_id, prompt_text, wait=False)
                    delivered = not (
                        isinstance(fallback_res, dict)
                        and (fallback_res.get("started") is False or bool(fallback_res.get("skipped")))
                    )
                    if delivered:
                        err_msg = None
                except Exception as fallback_exc:
                    err_msg = str(fallback_exc)
        except Exception as exc:
            err_msg = str(exc)

        lane = self.ledger.get_lane(lane.lane_id) or lane
        pane_id = lane.build_pane if role == "build" else (lane.brain_pane if role == "brain" else lane.orch_pane)
        meta = dict(lane.pipeline_meta or {})
        meta["agy_eligibility_error_stage"] = lane.stage
        meta["agy_eligibility_error_retries"] = next_attempt
        meta["agy_eligibility_error_last_at"] = time.time()
        meta["agy_eligibility_error_last_sig"] = err_sig
        if not delivered:
            updated_fail = self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
            self.ledger.record_event(
                "agy_eligibility_error_recovery_failed",
                {
                    "stage": lane.stage,
                    "role": role,
                    "pane_id": pane_id or failed_pane,
                    "target": target_name,
                    "action": action,
                    "rotated": rotated,
                    "attempts": next_attempt,
                    "error": err_msg or "delivery_failed",
                },
                lane_id=lane.lane_id,
            )
            self._record_agy_startup_error(
                updated_fail,
                role=role,
                pane_id=failed_pane,
                error_kind="eligibility_network_error",
                status_dict=st_for_log,
                expected_model=expected_model,
                recovered=False,
                attempts=next_attempt,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={
                    "source": "pane_eligibility_recovery_failed",
                    "action": action,
                    "rotated": rotated,
                    "error": err_msg or "delivery_failed",
                },
            )
            return updated_fail

        if lane.stage == "plan":
            cleaned_meta, _ = _clear_startup_pending_meta(meta)
            cleaned_meta["agy_eligibility_error_stage"] = lane.stage
            cleaned_meta["agy_eligibility_error_retries"] = next_attempt
            cleaned_meta["agy_eligibility_error_last_at"] = meta["agy_eligibility_error_last_at"]
            cleaned_meta["agy_eligibility_error_last_sig"] = err_sig
            meta = cleaned_meta
        prev_wake = lane.last_ceo_wake_key or ""
        updates: dict[str, Any] = {
            "status": "RUN",
            "blocker_summary": None,
            "failure_category": None,
            "pipeline_meta": meta,
            "ceo_wake_pending": 0,
            "ceo_wake_retries": 0,
        }
        if prev_wake.startswith(("block:", "stale:", "agy_eligibility:", "agy_model:")):
            updates["last_ceo_wake_key"] = None
            updates["last_ceo_wake_at"] = None
        updated = self.ledger.update_lane(lane.lane_id, **updates)
        self._drop_ceo_inbox_lane(lane.lane_id)
        self._lane_idle_since.pop(lane.lane_id, None)
        self._lane_watchdog_extensions.pop(lane.lane_id, None)
        if lane.stage == "plan":
            self._clear_intake_tracking(lane.lane_id)
        self._resolve_lane_alerts(lane.lane_id, resolved_by="agy_eligibility_error_recovered")
        self.ledger.record_event(
            "agy_eligibility_error_recovered",
            {
                "previous_status": lane.status,
                "stage": lane.stage,
                "role": role,
                "old_pane": failed_pane,
                "pane_id": pane_id or failed_pane,
                "target": target_name,
                "action": action,
                "rotated": rotated,
                "expected_model": expected_model,
                "attempts": next_attempt,
            },
            lane_id=lane.lane_id,
        )
        self._record_agy_startup_error(
            updated,
            role=role,
            pane_id=failed_pane,
            error_kind="eligibility_network_error",
            status_dict=st_for_log,
            expected_model=expected_model,
            recovered=True,
            attempts=next_attempt,
            err_sig=err_sig,
            excerpt=excerpt,
            meta={
                "source": "pane_eligibility_recovered",
                "action": action,
                "rotated": rotated,
                "new_pane": pane_id or "",
            },
        )
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    def _enter_await_intake(
        self,
        lane: LaneRecord,
        *,
        summary: str,
        statuses: dict[str, str],
    ) -> LaneRecord:
        was_await_intake = lane.status == "AWAIT_INTAKE"
        next_summary = summary
        if lane.blocker_summary:
            if summary == _GENERIC_INTAKE_SUMMARY or (was_await_intake and lane.blocker_summary != _GENERIC_INTAKE_SUMMARY):
                next_summary = lane.blocker_summary
        if was_await_intake and next_summary == lane.blocker_summary:
            return lane
        updates: dict[str, Any] = {
            "status": "AWAIT_INTAKE",
            "blocker_summary": next_summary,
        }
        if not was_await_intake:
            open_alerts = [
                a
                for a in self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
                if a.source not in LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES
            ]
            if not open_alerts:
                _, created = self.ledger.open_alert(
                    f"Intake input needed: {lane.lane_id}",
                    body=next_summary,
                    lane_id=lane.lane_id,
                    source="await_intake",
                    sound="request",
                )
                if created:
                    try:
                        self.herdr.notification_show(
                            f"Intake input needed: {lane.lane_id}",
                            body=next_summary,
                            sound="request",
                        )
                    except Exception:
                        pass
                    updates["human_escalations"] = int(lane.human_escalations or 0) + 1
        updated = self.ledger.update_lane(lane.lane_id, **updates)
        if not was_await_intake:
            try:
                self._publish_sidebar_stats(agent_statuses=statuses)
            except Exception:
                pass
        return updated

    def _detect_permission_block_info(
        self,
        lane: LaneRecord,
        statuses: dict[str, str],
        blocked_details: dict[str, tuple[str | None, str | None]] | None = None,
    ) -> dict[str, Any] | None:
        details_map = blocked_details if blocked_details is not None else self._pane_blocked_details
        blocked_entries: list[tuple[str, str]] = [
            (role, pid)
            for role, pid in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane))
            if pid and statuses.get(pid) == "blocked"
        ]
        for role, pid in blocked_entries:
            kind, msg = details_map.get(pid, (None, None))
            recent = ""
            if not self.dry_run:
                try:
                    recent = self.herdr.agent_read(pid, lines=30)
                except Exception:
                    recent = ""
            is_explicit_kind = str(kind or "").strip().lower() == "permission"
            if not is_explicit_kind and recent and not _is_genuine_pane_block(kind, recent):
                continue
            parsed = parse_permission_prompt(
                recent,
                status_kind=kind,
                status_msg=msg,
                role=role,
            )
            if is_explicit_kind or parsed.get("is_physical_permission"):
                detail = str(parsed.get("excerpt") or msg or summarize_blocked_pane_output(recent, fallback="") or "Command permission approval required in lane pane")
                return {
                    "role": role,
                    "pane_id": pid,
                    "agent_name": _agent_name(role, lane.lane_id),
                    "detail": detail,
                    "parsed": parsed,
                }
        return None

    def _detect_permission_block(
        self,
        lane: LaneRecord,
        statuses: dict[str, str],
        blocked_details: dict[str, tuple[str | None, str | None]] | None = None,
    ) -> tuple[bool, str | None]:
        info = self._detect_permission_block_info(lane, statuses, blocked_details=blocked_details)
        if info is not None:
            return True, str(info.get("detail") or "Command permission approval required in lane pane")
        return False, None

    def _resolve_lane_permission_blocks_if_unblocked(
        self,
        lane: LaneRecord,
        statuses: dict[str, str],
    ) -> LaneRecord:
        open_reqs = self.ledger.list_permission_requests(open_only=True, lane_id=lane.lane_id)
        if not open_reqs:
            return lane
        still_blocked_any = False
        for req in open_reqs:
            pid = req.pane_id
            cur_st = str(statuses.get(pid) or "").strip().lower() if pid else ""
            if pid and cur_st == "blocked":
                still_blocked_any = True
                continue
            recent = ""
            if pid and not self.dry_run:
                try:
                    recent = self.herdr.agent_read(pid, lines=15)
                except Exception:
                    recent = ""
            outcome = infer_resolution_outcome(recent, next_status=cur_st or None)
            self.ledger.resolve_permission_requests(request_id=req.request_id, outcome=outcome)
        if not still_blocked_any:
            self.ledger.resolve_alerts(
                lane_id=lane.lane_id,
                source="permission_blocked",
                resolved_by="permission_resolved",
            )
            if lane.status == "NEEDS_USER" and lane.failure_category == "permission_blocked":
                lane = self.ledger.update_lane(
                    lane.lane_id,
                    status="RUN",
                    blocker_summary=None,
                    failure_category=None,
                )
        return lane

    def _enter_permission_blocked(
        self,
        lane: LaneRecord,
        *,
        detail: str,
        statuses: dict[str, str],
        perm_info: Mapping[str, Any] | None = None,
    ) -> LaneRecord:
        clean_detail = detail.strip() or "Command permission approval required in lane pane"
        summary = (
            clean_detail
            if clean_detail.lower().startswith("permission ")
            else f"Permission required: {clean_detail}"
        )[:240]
        info = dict(perm_info or {})
        parsed = dict(info.get("parsed") or {}) if isinstance(info.get("parsed"), Mapping) else parse_permission_prompt(clean_detail)
        pane_id = str(info.get("pane_id") or "")
        role = str(info.get("role") or "")
        agent_name = str(info.get("agent_name") or "")
        if not pane_id:
            for r, pid in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane)):
                if pid and statuses.get(pid) == "blocked":
                    pane_id = pid
                    role = role or r
                    agent_name = agent_name or _agent_name(r, lane.lane_id)
                    break

        auto_mode_missing = False
        if pane_id and not self.dry_run:
            st_fn = getattr(self.herdr, "agy_bootstrap_status", None)
            if callable(st_fn):
                try:
                    st = st_fn(pane_id, require_model=False)
                    auto_mode_missing = isinstance(st, dict) and st.get("auto_mode") == "missing"
                except Exception:
                    auto_mode_missing = False
        if auto_mode_missing and "auto mode inactive" not in summary.lower():
            suffix = " (AGY --mode auto inactive)"
            summary = f"{summary[: 240 - len(suffix)]}{suffix}"

        perm_rec = None
        perm_created = True
        try:
            perm_rec, perm_created = self.ledger.open_permission_request(
                role=role or "lane",
                pane_id=pane_id,
                agent_name=agent_name,
                lane_id=lane.lane_id,
                repo_name=lane.repo_name,
                stage=lane.stage,
                workspace_id=lane.workspace_id or "",
                space_name=lane.lane_id,
                machine=lane.machine or "",
                prompt_kind=str(parsed.get("prompt_kind") or "permission"),
                tool_kind=str(parsed.get("tool_kind") or "command"),
                requested_action=str(parsed.get("requested_action") or clean_detail),
                normalized_pattern=str(parsed.get("normalized_pattern") or ""),
                suggested_rule=str(parsed.get("suggested_rule") or ""),
                bypass_sandbox=bool(parsed.get("bypass_sandbox")),
                excerpt=str(parsed.get("excerpt") or clean_detail),
            )
        except Exception:
            pass

        was_same = (
            lane.status == "NEEDS_USER"
            and lane.failure_category == "permission_blocked"
            and (
                lane.blocker_summary == summary
                or (perm_rec is not None and not perm_created)
            )
        )
        if was_same:
            return lane
        updates: dict[str, Any] = {
            "status": "NEEDS_USER",
            "blocker_summary": summary,
            "failure_category": "permission_blocked",
        }
        open_alerts = self.ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
        for alert in open_alerts:
            if alert.source == "await_intake":
                self.ledger.resolve_alerts(alert_id=alert.alert_id, resolved_by="permission_blocked")
        has_perm_alert = any(a.source == "permission_blocked" for a in open_alerts)
        if not has_perm_alert:
            _, created = self.ledger.open_alert(
                f"Permission needed: {lane.lane_id}",
                body=summary,
                lane_id=lane.lane_id,
                source="permission_blocked",
                sound="permission",
            )
            if created:
                try:
                    self.herdr.notification_show(
                        f"Permission needed: {lane.lane_id}",
                        body=summary,
                        sound="permission",
                        space_name=lane.lane_id,
                        pane_id=pane_id or None,
                    )
                except Exception:
                    pass
                updates["human_escalations"] = int(lane.human_escalations or 0) + 1
        updated = self.ledger.update_lane(lane.lane_id, **updates)
        try:
            self._publish_sidebar_stats(agent_statuses=statuses)
        except Exception:
            pass
        return updated

    @staticmethod
    def _stale_idle_threshold() -> float:
        raw = os.environ.get("FACTORY_STALE_IDLE_SECONDS", "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        return SIDEBAR_STALE_IDLE_SECONDS

    @staticmethod
    def _wiki_lock_stale_threshold() -> float:
        raw = os.environ.get("FACTORY_WIKI_LOCK_STALE_SECONDS", "").strip()
        if raw:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        return DEFAULT_WIKI_LOCK_STALE_SECONDS

    def _publish_sidebar_stats(
        self,
        *,
        agent_statuses: dict[str, str] | None = None,
        ceo_blocked: bool = False,
    ) -> None:
        self._refresh_fleet_config()
        if not self.dry_run and not self.herdr.is_inside_herdr():
            return
        now = time.monotonic()
        refresh_sec = 45.0
        ttl_ms = 120000
        statuses = agent_statuses or {}
        stale_after = self._stale_idle_threshold()

        def _send(
            ws_id: str,
            token_name: str,
            value: str,
            *,
            extra_tokens: dict[str, str] | None = None,
        ) -> None:
            extras = {k: v for k, v in (extra_tokens or {}).items() if v}
            cache_val = f"{value}|{json.dumps(extras, sort_keys=True)}" if extras else value
            prev = self._sidebar_meta_cache.get(ws_id)
            if prev is not None and prev[0] == token_name and prev[1] == cache_val and (now - prev[2]) < refresh_sec:
                return
            payload_tokens = {token_name: value, **extras}
            clear_list = [
                tok
                for tok in (*SIDEBAR_TOKENS, *SIDEBAR_AUX_TOKENS)
                if tok not in payload_tokens
            ]
            try:
                self.herdr.workspace_report_metadata(
                    ws_id,
                    source="factory-ctl",
                    tokens=payload_tokens,
                    clear_tokens=clear_list,
                    ttl_ms=ttl_ms,
                )
                self._sidebar_meta_cache[ws_id] = (token_name, cache_val, now)
            except Exception:
                pass

        attention_count = 0
        permission_count = 0
        ceo_count = 0
        stale_count = 0
        warn_count = 0
        alert_lane_ids: set[str] = set()
        perm_lane_ids: set[str] = set()
        remote_lanes: list[LaneRecord] = []
        remote_tokens: list[TokenUsageRecord] = []
        all_local_lanes = self.ledger.list_lanes(active_only=False)
        local_closed_lane_ids = {
            ln.lane_id for ln in all_local_lanes if ln.status in ("CLEANED", "CANCELLED")
        }
        open_perm_reqs = [
            req
            for req in self.ledger.list_permission_requests(open_only=True)
            if not (req.lane_id and req.lane_id in local_closed_lane_ids)
        ]
        open_perm_by_lane: dict[str, list[str]] = {}
        for req in open_perm_reqs:
            if req.lane_id:
                open_perm_by_lane.setdefault(req.lane_id, [])
                if req.pane_id and req.pane_id not in open_perm_by_lane[req.lane_id]:
                    open_perm_by_lane[req.lane_id].append(req.pane_id)
        ceo_perm_active = bool(self._ceo_blocked_is_permission) or any(
            req.role == "ceo" and not req.lane_id for req in open_perm_reqs
        )
        proactive_perm_active = bool(self._proactive_blocked_is_permission) or any(
            req.role == "proactive" and not req.lane_id for req in open_perm_reqs
        )
        if ceo_perm_active:
            permission_count += 1
        if proactive_perm_active:
            permission_count += 1
        try:
            wall_now = time.time()
            token_totals: dict[str, int] = {}
            for row in self.ledger.list_token_usage():
                if row.lane_id and row.status == "observed":
                    token_totals[row.lane_id] = (
                        token_totals.get(row.lane_id, 0)
                        + int(row.input_tokens or 0)
                        + int(row.cache_read_tokens or 0)
                        + int(row.output_tokens or 0)
                    )
            active_ids: set[str] = set()
            for lane in all_local_lanes:
                if lane.status in ("CLEANED", "CANCELLED") or not lane.workspace_id:
                    continue
                active_ids.add(lane.lane_id)
                idle_seconds, _all_idle, has_blocked_pane = self._track_lane_idle_seconds(
                    lane,
                    statuses=statuses,
                    mono_now=now,
                )
                lane_perm_panes = list(open_perm_by_lane.get(lane.lane_id) or ())
                for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane):
                    if not pid or statuses.get(pid) != "blocked":
                        continue
                    kind, _msg = self._pane_blocked_details.get(pid, (None, None))
                    if str(kind or "").strip().lower() == "permission" and pid not in lane_perm_panes:
                        lane_perm_panes.append(pid)
                has_perm_block = bool(lane_perm_panes) or (
                    lane.status == "NEEDS_USER" and lane.failure_category == "permission_blocked"
                )
                if has_perm_block and not lane_perm_panes:
                    lane_perm_panes = [
                        pid
                        for pid in (lane.orch_pane, lane.brain_pane, lane.build_pane)
                        if pid and statuses.get(pid) == "blocked"
                    ]

                progress = (
                    resolve_lane_progress(lane.worktree_path, lane_id=lane.lane_id)
                    if lane.status == "RUN"
                    else None
                )
                token_name, text = format_lane_sidebar_badge(
                    lane,
                    token_total=token_totals.get(lane.lane_id),
                    now=wall_now,
                    idle_seconds=idle_seconds,
                    stale_after_seconds=stale_after,
                    has_blocked_pane=has_blocked_pane,
                    has_permission_block=has_perm_block,
                    progress=progress,
                )
                if token_name == "factory_perm":
                    permission_count += 1
                    perm_lane_ids.add(lane.lane_id)
                elif token_name == "factory_alert":
                    attention_count += 1
                    alert_lane_ids.add(lane.lane_id)
                elif lane.status == "NEEDS_CEO":
                    ceo_count += 1
                elif token_name == "factory_warn" and lane.status == "RUN":
                    stale_count += 1
                extra_toks = {"factory_perm_panes": ",".join(lane_perm_panes)} if token_name == "factory_perm" and lane_perm_panes else None
                _send(lane.workspace_id, token_name, text, extra_tokens=extra_toks)
            for alert in self.ledger.list_alerts(open_only=True):
                if alert.source in ("ceo_permission", "proactive_permission", "permission_blocked"):
                    continue
                if alert.source in NON_ATTENTION_ALERT_SOURCES:
                    warn_count += 1
                    continue
                if ceo_blocked and alert.source == "ceo_blocked":
                    continue
                if alert.lane_id is None or (alert.lane_id not in alert_lane_ids and alert.lane_id not in perm_lane_ids):
                    attention_count += 1
            for snap in self._fleet_snapshots:
                if not snap.ok:
                    continue
                remote_tokens.extend(snap.token_usage)
                remote_alert_lane_ids: set[str] = set()
                remote_perm_lane_ids: set[str] = set()
                remote_ceo_lane_ids: set[str] = set()
                remote_open_perm_lanes: set[str] = set()
                remote_closed_lane_ids = {
                    rlane.lane_id for rlane in snap.lanes if rlane.status in ("CLEANED", "CANCELLED")
                }
                for rreq in snap.permission_requests:
                    if rreq.status != "open":
                        continue
                    if rreq.lane_id and rreq.lane_id in remote_closed_lane_ids:
                        continue
                    if rreq.lane_id:
                        remote_open_perm_lanes.add(rreq.lane_id)
                    else:
                        permission_count += 1
                for rlane in snap.lanes:
                    remote_lanes.append(rlane)
                    if rlane.status in ("CLEANED", "CANCELLED"):
                        continue
                    r_has_blocked = any(
                        snap.agent_statuses.get(pid) == "blocked"
                        for pid in (rlane.orch_pane, rlane.brain_pane, rlane.build_pane)
                        if pid
                    )
                    r_has_perm = rlane.lane_id in remote_open_perm_lanes or (
                        rlane.status == "NEEDS_USER" and rlane.failure_category == "permission_blocked"
                    )
                    r_prog = snap.progress.get(rlane.lane_id) if rlane.status == "RUN" else None
                    r_tok, _r_text = format_lane_sidebar_badge(
                        rlane,
                        now=wall_now,
                        has_blocked_pane=r_has_blocked,
                        has_permission_block=r_has_perm,
                        progress=r_prog,
                    )
                    if r_tok == "factory_perm":
                        permission_count += 1
                        remote_perm_lane_ids.add(rlane.lane_id)
                    elif r_tok == "factory_alert":
                        attention_count += 1
                        remote_alert_lane_ids.add(rlane.lane_id)
                    elif rlane.status == "NEEDS_CEO":
                        ceo_count += 1
                        remote_ceo_lane_ids.add(rlane.lane_id)
                    elif r_tok == "factory_warn" and rlane.status == "RUN":
                        stale_count += 1
                for ralert in snap.open_alerts:
                    if ralert.source in ("ceo_permission", "proactive_permission", "permission_blocked"):
                        continue
                    if ralert.source in NON_ATTENTION_ALERT_SOURCES:
                        warn_count += 1
                        continue
                    if ralert.lane_id is None or (ralert.lane_id not in remote_alert_lane_ids and ralert.lane_id not in remote_perm_lane_ids):
                        attention_count += 1
                for pkt in snap.pending_ceo_packets:
                    raw_lid = str(pkt.get("lane_id") or "")
                    q_lid = qualify_machine_key(snap.machine, raw_lid) if raw_lid else ""
                    if q_lid and (q_lid in remote_ceo_lane_ids or q_lid in remote_alert_lane_ids or q_lid in remote_perm_lane_ids):
                        continue
                    ceo_count += 1
            for stale_id in list(self._lane_idle_since):
                if stale_id not in active_ids:
                    self._lane_idle_since.pop(stale_id, None)
            for stale_id in list(self._lane_intake_seen_working):
                if stale_id not in active_ids:
                    self._lane_intake_seen_working.discard(stale_id)
            for stale_id in list(self._lane_plan_brain_seen_working):
                if stale_id not in active_ids:
                    self._lane_plan_brain_seen_working.discard(stale_id)
            for stale_id in list(self._lane_intake_idle_since):
                if stale_id not in active_ids:
                    self._lane_intake_idle_since.pop(stale_id, None)
            for stale_id in list(self._lane_last_intake_status):
                if stale_id not in active_ids:
                    self._lane_last_intake_status.pop(stale_id, None)
            for stale_id in list(self._lane_progress_extensions):
                if stale_id not in active_ids:
                    self._lane_progress_extensions.pop(stale_id, None)
        except Exception:
            pass

        try:
            hq_ws, _ = self._find_existing_hq()
            if not hq_ws and self.fleet_config.is_worker():
                hq_ws = self._find_existing_worker()
            if hq_ws:
                report = compute_stats(
                    self.ledger,
                    include_jev=False,
                    extra_lanes=remote_lanes or None,
                    extra_token_usage=remote_tokens or None,
                )
                display_max_lanes = resolve_fleet_max_lanes(
                    self.max_lanes,
                    self._fleet_snapshots,
                    is_master=self.fleet_config.is_master(),
                    local_active_lanes=self.ledger.active_lane_count(),
                )
                hq_tok, hq_text = format_hq_sidebar_badge(
                    report,
                    max_lanes=display_max_lanes,
                    attention_count=attention_count,
                    ceo_count=ceo_count,
                    stale_count=stale_count,
                    warn_count=warn_count,
                    ceo_blocked=ceo_blocked and not ceo_perm_active,
                    permission_count=permission_count,
                    ceo_permission=ceo_perm_active,
                )
                hq_extra = (
                    {"factory_perm_panes": self._ceo_pane_id}
                    if ceo_perm_active and self._ceo_pane_id
                    else None
                )
                _send(hq_ws, hq_tok, hq_text, extra_tokens=hq_extra)
            proactive_ws, _ = self._find_existing_proactive()
            if proactive_ws:
                if proactive_perm_active:
                    p_extra = {"factory_perm_panes": self._proactive_pane_id} if self._proactive_pane_id else None
                    _send(proactive_ws, "factory_perm", "🔑PERM", extra_tokens=p_extra)
                else:
                    _send(proactive_ws, "factory_stats", "active")
            dec_ws = self._find_existing_decisions()
            if dec_ws:
                decisions_count = self._pending_decisions_badge_count()
                queued_count = len(self._collect_undelivered_human_decisions())
                if decisions_count > 0:
                    _send(dec_ws, "factory_alert", f"▲{decisions_count} DECIDE")
                elif ceo_blocked and not ceo_perm_active:
                    _send(dec_ws, "factory_alert", "▲CEO BLOCKED")
                elif queued_count > 0:
                    _send(dec_ws, "factory_warn", f"◌{queued_count} queued")
                else:
                    _send(dec_ws, "factory_stats", "✓ clear")
            dep_ws = self._find_existing_deployments()
            if dep_ws:
                dep_sum = self._deployments_badge_summary()
                if dep_sum["failed"] > 0:
                    fix_suffix = f" · ⚙{dep_sum['remediating']}" if dep_sum["remediating"] > 0 else ""
                    _send(dep_ws, "factory_alert", f"▲{dep_sum['failed']} FAIL{fix_suffix}")
                elif dep_sum["awaiting"] > 0:
                    stalled_suffix = (
                        f" · ⏱{dep_sum['stalled_approvals']}"
                        if dep_sum.get("stalled_approvals", 0) > 0
                        else ""
                    )
                    _send(dep_ws, "factory_warn", f"◌{dep_sum['awaiting']} APPROVE{stalled_suffix}")
                elif dep_sum["live"] > 0:
                    _send(dep_ws, "factory_stats", f"●{dep_sum['live']} LIVE")
                else:
                    _send(dep_ws, "factory_stats", "✓ clear")
        except Exception:
            pass

    def _collect_herdr_agent_state(self) -> tuple[dict[str, str], str | None, str | None]:
        statuses: dict[str, str] = {}
        blocked_details: dict[str, tuple[str | None, str | None]] = {}
        ceo_pane: str | None = None
        ceo_status: str | None = None
        proactive_pane: str | None = None
        proactive_status: str | None = None
        self._last_collected_agents = []
        if self.dry_run or not self.herdr.is_inside_herdr():
            self._pane_blocked_details = blocked_details
            self._ceo_pane_id = None
            self._proactive_pane_id = None
            self._proactive_live_status = None
            return statuses, ceo_pane, ceo_status

        try:
            agents = self.herdr.agent_list()
        except Exception:
            self._pane_blocked_details = blocked_details
            return statuses, ceo_pane, ceo_status

        agent_dicts = [a for a in (agents or ()) if isinstance(a, dict)]
        self._last_collected_agents = agent_dicts
        try:
            self._record_agent_sessions(agent_dicts)
        except Exception:
            pass
        for agent in agent_dicts:
            pid = str(agent.get("pane_id") or "")
            st = agent.get("agent_status") or agent.get("status")
            st_str = str(st) if st else ""
            if pid and st_str:
                statuses[pid] = st_str
                st_kind = agent.get("status_kind")
                st_msg = agent.get("status_msg")
                if st_kind or st_msg:
                    blocked_details[pid] = (
                        str(st_kind) if st_kind else None,
                        str(st_msg) if st_msg else None,
                    )
            agent_name_low = str(agent.get("name") or "").strip().lower()
            if agent_name_low == "ceo":
                ceo_pane = pid or ceo_pane
                norm = st_str.strip().lower()
                if norm:
                    ceo_status = norm
            elif agent_name_low == "proactive":
                proactive_pane = pid or proactive_pane
                norm = st_str.strip().lower()
                if norm:
                    proactive_status = norm
        self._pane_blocked_details = blocked_details
        self._ceo_pane_id = ceo_pane
        self._proactive_pane_id = proactive_pane
        self._proactive_live_status = proactive_status
        return statuses, ceo_pane, ceo_status

    @staticmethod
    def _auto_restore_enabled() -> bool:
        raw = os.environ.get("FACTORY_AUTO_RESTORE_AGENTS", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    @staticmethod
    def _restore_cooldown_seconds() -> float:
        raw = os.environ.get("FACTORY_RESTORE_COOLDOWN_SECONDS", "").strip()
        if not raw:
            return 60.0
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 60.0

    def _find_hq_ceo_pane(self, workspace_id: str, all_panes: dict[str, dict[str, Any]]) -> str | None:
        board_panes, beads_panes, stats_panes = self._known_hq_panes(workspace_id)
        excluded = board_panes | beads_panes | stats_panes
        for ev in reversed(self.ledger.list_events(kind="factory_up")):
            if str(ev.payload.get("workspace_id") or "") != workspace_id:
                continue
            cp = ev.payload.get("ceo_pane")
            if cp and str(cp) in all_panes and str(cp) not in excluded:
                return str(cp)
        for pane in all_panes.values():
            if str(pane.get("workspace_id") or "") != workspace_id or not pane.get("pane_id"):
                continue
            pid = str(pane["pane_id"])
            if pid in excluded:
                continue
            if (
                self._pane_is_watch_board(pane, board_panes)
                or self._pane_is_beads_tracker(pane, beads_panes)
                or self._pane_is_stats_watch(pane, stats_panes)
            ):
                continue
            return pid
        return None

    def restore_agents(
        self,
        *,
        lane_id: str | None = None,
        include_hq: bool = True,
        dry_run: bool = False,
        _enforce_limits: bool = False,
        _live_agents: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Restore dead agent panes in place when their underlying pane is an interactive shell."""
        restored: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        if _live_agents is not None:
            live_agents = _live_agents
        elif self.dry_run:
            live_agents = []
        else:
            try:
                live_agents = [a for a in self.herdr.agent_list() if isinstance(a, dict)]
            except Exception:
                live_agents = []

        live_names = {str(a["name"]) for a in live_agents if a.get("name")}
        live_panes = {str(a["pane_id"]) for a in live_agents if a.get("pane_id")}
        for pid in live_panes:
            self._restore_attempts.pop(pid, None)

        all_panes: dict[str, dict[str, Any]] = {}
        if not self.dry_run:
            try:
                for p in self.herdr.pane_list():
                    if isinstance(p, dict) and p.get("pane_id"):
                        all_panes[str(p["pane_id"])] = p
            except Exception:
                all_panes = {}

        cooldown = self._restore_cooldown_seconds()
        agy_home = self._agy_home()

        def _attempt_restore(
            *,
            pane_id: str,
            name: str,
            role: str,
            lane_obj: LaneRecord | None,
            resume_sid: str | None,
            launch_fn: Callable[[str | None], None],
        ) -> None:
            if pane_id in live_panes or name in live_names:
                return
            if not self.dry_run and pane_id not in all_panes:
                skipped.append({"name": name, "pane_id": pane_id, "reason": "pane_missing"})
                return
            now_ts = time.time()
            last_ts, attempts = self._restore_attempts.get(pane_id, (0.0, 0))
            if _enforce_limits:
                if attempts >= 3:
                    skipped.append({"name": name, "pane_id": pane_id, "reason": "max_attempts"})
                    return
                if last_ts > 0.0 and (now_ts - last_ts) < cooldown:
                    skipped.append({"name": name, "pane_id": pane_id, "reason": "cooldown"})
                    return
            if not self.dry_run and not self.herdr.pane_is_shell(pane_id):
                skipped.append({"name": name, "pane_id": pane_id, "reason": "not_shell"})
                return

            has_valid_resume = bool(
                resume_sid
                and is_valid_agy_session_id(resume_sid)
                and agy_conversation_exists(resume_sid, agy_home=agy_home)
            )
            effective_sid = resume_sid if has_valid_resume else None
            entry = {
                "name": name,
                "pane_id": pane_id,
                "role": role,
                "lane_id": lane_obj.lane_id if lane_obj else None,
                "session_id": effective_sid,
                "resumed_session": has_valid_resume,
            }
            if dry_run or self.dry_run:
                entry["dry_run"] = True
                restored.append(entry)
                return

            self._restore_attempts[pane_id] = (now_ts, attempts + 1)
            try:
                launch_fn(effective_sid)
            except HerdrError as exc:
                err_text = f"{exc} {exc.stderr}".lower()
                if "agent_not_ready" in err_text or "blocked during startup" in err_text:
                    entry["blocked"] = True
                else:
                    skipped.append({"name": name, "pane_id": pane_id, "reason": f"error: {exc}"})
                    return
            except Exception as exc:
                skipped.append({"name": name, "pane_id": pane_id, "reason": f"error: {exc}"})
                return

            self.ledger.record_event(
                "pane_session_restored",
                entry,
                lane_id=lane_obj.lane_id if lane_obj else None,
            )
            restored.append(entry)

        if include_hq and lane_id is None and not self.dry_run and not self.fleet_config.is_worker():
            hq_dir = self.ledger.db_path.parent
            ws_by_name: dict[str, str] = {}
            try:
                for ws in self.herdr.workspace_list():
                    if isinstance(ws, dict) and ws.get("name") and ws.get("workspace_id"):
                        ws_by_name[str(ws["name"])] = str(ws["workspace_id"])
            except Exception:
                ws_by_name = {}
            existing_hq = ws_by_name.get("factory-hq")
            if existing_hq and "ceo" not in live_names:
                ceo_pane = self._find_hq_ceo_pane(existing_hq, all_panes)
                if ceo_pane:
                    ceo_settings = self._write_ceo_settings(hq_dir)
                    ceo_sid = self._resolve_singleton_resume_session("ceo", pane_id=ceo_pane)
                    _attempt_restore(
                        pane_id=ceo_pane,
                        name="ceo",
                        role="ceo",
                        lane_obj=None,
                        resume_sid=ceo_sid,
                        launch_fn=lambda sid: self._launch_ceo_in_pane(ceo_pane, ceo_settings, resume_session_id=sid),
                    )
            proactive_cfg = self._explicit_proactive_config or load_proactive_config()
            existing_pro = ws_by_name.get("factory-proactive")
            if proactive_cfg.enabled and existing_pro and "proactive" not in live_names:
                pro_pane = next(
                    (
                        str(p["pane_id"])
                        for p in all_panes.values()
                        if str(p.get("workspace_id") or "") == existing_pro and p.get("pane_id")
                    ),
                    None,
                )
                if pro_pane:
                    pro_settings = self._write_proactive_settings(hq_dir)
                    pro_sid = self._resolve_singleton_resume_session("proactive", pane_id=pro_pane)
                    _attempt_restore(
                        pane_id=pro_pane,
                        name="proactive",
                        role="proactive",
                        lane_obj=None,
                        resume_sid=pro_sid,
                        launch_fn=lambda sid: self._launch_proactive_in_pane(
                            pro_pane,
                            pro_settings,
                            resume_session_id=sid,
                        ),
                    )

        lanes = self.ledger.list_lanes(active_only=True)
        for lane in lanes:
            if lane_id is not None and lane.lane_id != lane_id:
                continue
            wt_path = Path(lane.worktree_path)
            if not wt_path.exists():
                continue
            configured_roles = [
                (role, pid)
                for role, pid in (
                    ("orch", lane.orch_pane),
                    ("brain", lane.brain_pane),
                    ("build", lane.build_pane),
                )
                if pid
            ]
            if not configured_roles:
                continue
            missing_any_pane = any(
                pid not in live_panes and _agent_name(role, lane.lane_id) not in live_names
                for role, pid in configured_roles
            )
            settings_path = wt_path / ".factory" / "pane-settings.json"
            if not missing_any_pane and settings_path.exists():
                continue
            lane_settings = self._write_lane_settings(wt_path, repo_name=lane.repo_name, repo_root=lane.repo_root)
            add_dir_args = _lane_add_dir_args(lane.repo_root)
            lane_brain_model = self._lane_brain_model(lane)
            role_specs: list[tuple[str, str | None, list[str]]] = [
                (
                    "orch",
                    lane.orch_pane,
                    _build_agy_pane_args(
                        model=MODEL_ORCHESTRATOR,
                        effort="high",
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("orch", lane.lane_id)),
                    ),
                ),
                (
                    "brain",
                    lane.brain_pane,
                    _build_agy_pane_args(
                        model=lane_brain_model,
                        effort=model_effort_for(lane_brain_model, default="high"),
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("brain", lane.lane_id)),
                    ),
                ),
                (
                    "build",
                    lane.build_pane,
                    _build_agy_pane_args(
                        model=lane.builder_model,
                        effort=model_effort_for(lane.builder_model, default="medium"),
                        settings_path=lane_settings,
                        add_dir_args=add_dir_args,
                        log_file=self._agy_pane_log_path(_agent_name("build", lane.lane_id)),
                    ),
                ),
            ]
            for role, pid, base_args in role_specs:
                if not pid:
                    continue
                agent_name = _agent_name(role, lane.lane_id)
                sid = self._resolve_lane_resume_session(lane, role, pane_id=pid)

                def _launch_role(
                    resolved_sid: str | None,
                    *,
                    _name: str = agent_name,
                    _pid: str = pid,
                    _base_args: list[str] = base_args,
                ) -> None:
                    args = build_agy_resume_args(_base_args, resolved_sid, agy_home=agy_home)
                    self.herdr.agent_start(_name, kind="agy", pane_id=_pid, args=args)

                _attempt_restore(
                    pane_id=pid,
                    name=agent_name,
                    role=role,
                    lane_obj=lane,
                    resume_sid=sid,
                    launch_fn=_launch_role,
                )

        return {"restored": restored, "skipped": skipped}

    def _maybe_restore_dead_agent_panes(self, live_agents: list[dict[str, Any]]) -> dict[str, Any]:
        if self.dry_run or not self.herdr.is_inside_herdr() or not self._auto_restore_enabled():
            return {"restored": [], "skipped": []}
        return self.restore_agents(include_hq=True, dry_run=False, _enforce_limits=True, _live_agents=live_agents)

    @staticmethod
    def _auto_rotate_hq_enabled() -> bool:
        raw = os.environ.get("FACTORY_HQ_AUTO_ROTATE", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    @staticmethod
    def _hq_rotate_thresholds() -> tuple[int, int, float]:
        def _env_int(name: str, default: int) -> int:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                return max(0, int(raw))
            except ValueError:
                return default

        max_ctx = _env_int("FACTORY_HQ_MAX_CONTEXT_TOKENS", DEFAULT_HQ_ROTATE_CONTEXT_TOKENS)
        max_turns = _env_int("FACTORY_HQ_MAX_TURNS", DEFAULT_HQ_ROTATE_TURNS)
        max_age = DEFAULT_HQ_ROTATE_AGE_SECONDS
        raw_age_s = os.environ.get("FACTORY_HQ_MAX_AGE_SECONDS", "").strip()
        raw_age_h = os.environ.get("FACTORY_HQ_MAX_AGE_HOURS", "").strip()
        if raw_age_s:
            try:
                max_age = max(0.0, float(raw_age_s))
            except ValueError:
                pass
        elif raw_age_h:
            try:
                max_age = max(0.0, float(raw_age_h) * 3600.0)
            except ValueError:
                pass
        return max_ctx, max_turns, max_age

    @staticmethod
    def _hq_rotate_min_context_tokens() -> int:
        raw = os.environ.get("FACTORY_HQ_MIN_CONTEXT_TOKENS", "").strip()
        if not raw:
            return DEFAULT_HQ_ROTATE_MIN_CONTEXT_TOKENS
        try:
            return max(0, int(raw))
        except ValueError:
            return DEFAULT_HQ_ROTATE_MIN_CONTEXT_TOKENS

    @staticmethod
    def _hq_rotate_quiet_seconds() -> float:
        raw = os.environ.get("FACTORY_HQ_ROTATE_QUIET_SECONDS", "").strip()
        if not raw:
            return DEFAULT_HQ_ROTATE_QUIET_SECONDS
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_HQ_ROTATE_QUIET_SECONDS

    def _read_agy_session_metrics(self, session_id: str | None) -> dict[str, Any]:
        empty: dict[str, Any] = {
            "context_tokens": None,
            "session_started_at": None,
            "session_turns": None,
            "last_record_type": None,
            "last_record_status": None,
            "last_record_has_content": True,
            "last_activity_ts": None,
        }
        if not is_valid_agy_session_id(session_id):
            return empty
        sid = str(session_id).strip()
        brain_dir = self.agy_brain_dir or (Path.home() / ".gemini/antigravity-cli/brain")
        transcript_path = brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript_path.is_file():
            return empty

        started_at: float | None = None
        context_tokens: int | None = None
        user_turns = 0
        planner_turns = 0
        last_record_type: str | None = None
        last_record_status: str | None = None
        last_record_has_content = True
        last_activity_ts: float | None = None
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    rtype = str(rec.get("type") or "").strip().upper()
                    rstatus = str(rec.get("status") or "").strip().upper()
                    raw_created = rec.get("created_at")
                    rec_ts = parse_iso_timestamp(str(raw_created)) if raw_created else None
                    if started_at is None and rec_ts is not None:
                        started_at = rec_ts
                    if rec_ts is not None and (last_activity_ts is None or rec_ts > last_activity_ts):
                        last_activity_ts = rec_ts
                    content = rec.get("content")
                    if isinstance(content, str) and "Completed At:" in content:
                        m = _COMPLETED_AT_RE.search(content)
                        if m:
                            comp_ts = parse_iso_timestamp(m.group(1))
                            if comp_ts is not None and (last_activity_ts is None or comp_ts > last_activity_ts):
                                last_activity_ts = comp_ts
                    if rtype == "USER_INPUT":
                        user_turns += 1
                    elif rtype == "PLANNER_RESPONSE":
                        planner_turns += 1
                        inp = rec.get("input_tokens")
                        cache_r = rec.get("cache_read_tokens")
                        if isinstance(inp, (int, float)) or isinstance(cache_r, (int, float)):
                            context_tokens = int(inp or 0) + int(cache_r or 0)
                    if rtype:
                        last_record_type = rtype
                        last_record_status = rstatus
                        if "content" in rec:
                            if isinstance(content, str):
                                last_record_has_content = bool(content.strip())
                            else:
                                last_record_has_content = bool(content)
                        else:
                            last_record_has_content = True
        except OSError:
            return empty
        session_turns: int | None = user_turns if user_turns > 0 else (planner_turns if planner_turns > 0 else None)
        return {
            "context_tokens": context_tokens,
            "session_started_at": started_at,
            "session_turns": session_turns,
            "last_record_type": last_record_type,
            "last_record_status": last_record_status,
            "last_record_has_content": last_record_has_content,
            "last_activity_ts": last_activity_ts,
        }

    def _find_singleton_pane_and_agent(
        self,
        role: str,
        *,
        live_agents: list[dict[str, Any]] | None = None,
    ) -> tuple[str | None, str | None, dict[str, Any] | None]:
        ws_label = "factory-hq" if role == "ceo" else "factory-proactive"
        ws_id: str | None = None
        try:
            for ws in self.herdr.workspace_list():
                if not isinstance(ws, dict):
                    continue
                label = str(ws.get("label") or ws.get("name") or "").strip().lower()
                if label == ws_label and ws.get("workspace_id"):
                    ws_id = str(ws["workspace_id"])
                    break
        except Exception:
            ws_id = None

        agents = live_agents
        if agents is None:
            if self.dry_run:
                agents = []
            else:
                try:
                    agents = [a for a in self.herdr.agent_list() if isinstance(a, dict)]
                except Exception:
                    agents = []

        matched_agent: dict[str, Any] | None = None
        for ag in agents:
            if not isinstance(ag, dict):
                continue
            if str(ag.get("name") or "").strip().lower() == role:
                matched_agent = ag
                if not ws_id and ag.get("workspace_id"):
                    ws_id = str(ag["workspace_id"])
                break

        pane_id: str | None = None
        if matched_agent and matched_agent.get("pane_id"):
            pane_id = str(matched_agent["pane_id"])
        elif ws_id:
            try:
                panes = self.herdr.pane_list(ws_id)
            except Exception:
                panes = []
            pane_map = {
                str(p["pane_id"]): p
                for p in panes
                if isinstance(p, dict) and p.get("pane_id")
            }
            if role == "ceo":
                pane_id = self._find_hq_ceo_pane(ws_id, pane_map)
            elif panes and isinstance(panes[0], dict) and panes[0].get("pane_id"):
                pane_id = str(panes[0]["pane_id"])
        return ws_id, pane_id, matched_agent

    def _singleton_context_metrics(
        self,
        role: str,
        pane_id: str | None,
        agent_info: Mapping[str, Any] | None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ref_now = time.time() if now is None else float(now)
        info: dict[str, Any] = dict(agent_info) if isinstance(agent_info, Mapping) else {}
        if pane_id and not self.dry_run and (
            info.get("turn") is None
            or not self._extract_agent_session_id(info)
            or info.get("created_ms") is None
        ):
            try:
                probed = self.herdr.agent_get(pane_id)
                if isinstance(probed, dict):
                    for k, v in probed.items():
                        if k not in info or info[k] is None:
                            info[k] = v
            except Exception:
                pass

        sid = self._extract_agent_session_id(info) or self._read_hq_sessions().get(role)
        tx_metrics = self._read_agy_session_metrics(sid)
        raw_turn = info.get("turn")
        pane_turns = int(raw_turn) if isinstance(raw_turn, (int, float)) and not isinstance(raw_turn, bool) else None
        turns = tx_metrics.get("session_turns") if tx_metrics.get("session_turns") is not None else pane_turns
        started_at: float | None = None
        if isinstance(tx_metrics.get("session_started_at"), (int, float)):
            started_at = float(tx_metrics["session_started_at"])
        else:
            raw_created_ms = info.get("created_ms")
            if isinstance(raw_created_ms, (int, float)) and raw_created_ms > 0:
                started_at = float(raw_created_ms) / 1000.0
        age_seconds = max(0.0, ref_now - started_at) if started_at is not None else None
        return {
            "session_id": sid,
            "context_tokens": tx_metrics.get("context_tokens"),
            "turns": turns,
            "age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
            "last_activity_ts": tx_metrics.get("last_activity_ts"),
            "last_record_type": tx_metrics.get("last_record_type"),
            "last_record_status": tx_metrics.get("last_record_status"),
            "last_record_has_content": tx_metrics.get("last_record_has_content", True),
        }

    @staticmethod
    def _is_singleton_transcript_active(
        metrics: Mapping[str, Any],
        *,
        now: float,
        quiet_seconds: float,
    ) -> tuple[bool, str]:
        last_type = str(metrics.get("last_record_type") or "").strip().upper()
        last_status = str(metrics.get("last_record_status") or "").strip().upper()
        has_content = bool(metrics.get("last_record_has_content", True))
        if last_status in ("RUNNING", "PENDING", "IN_PROGRESS"):
            return True, "transcript_running"
        if last_type in ("USER_INPUT", "GENERIC", "RUN_COMMAND", "TOOL_CALL", "SYSTEM_MESSAGE"):
            return True, f"transcript_mid_turn:{last_type.lower()}"
        if last_type == "PLANNER_RESPONSE" and not has_content:
            return True, "transcript_mid_tool_loop"
        last_ts = metrics.get("last_activity_ts")
        if quiet_seconds > 0.0 and isinstance(last_ts, (int, float)) and (now - float(last_ts)) < quiet_seconds:
            return True, f"transcript_recent<{int(quiet_seconds)}s"
        return False, ""

    def _is_singleton_rotation_due(self, metrics: Mapping[str, Any]) -> tuple[bool, str]:
        max_ctx, max_turns, max_age = self._hq_rotate_thresholds()
        ctx = metrics.get("context_tokens")
        turns = metrics.get("turns")
        age = metrics.get("age_seconds")
        if max_ctx > 0 and isinstance(ctx, (int, float)) and ctx >= max_ctx:
            return True, f"context_tokens>={max_ctx}"
        if max_turns > 0 and isinstance(turns, (int, float)) and turns >= max_turns:
            return True, f"turns>={max_turns}"
        if max_age > 0 and isinstance(age, (int, float)) and age >= max_age:
            return True, f"age>={int(max_age)}s"
        return False, ""

    def rotate_singleton_agent(
        self,
        role: str,
        *,
        force: bool = False,
        if_due: bool = False,
        min_context_tokens: int | None = None,
        reason: str = "manual",
        live_agents: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Rotate `ceo` or `proactive` in-place to a fresh cold AGY session."""
        norm_role = role.strip().lower()
        if norm_role not in ("ceo", "proactive"):
            raise ValueError(f"Unsupported singleton role: {role!r}")
        if self.fleet_config.is_worker():
            return {"role": norm_role, "rotated": False, "reason": "worker_node"}

        ws_id, pane_id, agent_info = self._find_singleton_pane_and_agent(norm_role, live_agents=live_agents)
        if not ws_id or not pane_id:
            return {"role": norm_role, "rotated": False, "reason": "not_running"}

        status = ""
        if isinstance(agent_info, dict):
            status = str(agent_info.get("agent_status") or agent_info.get("status") or "").strip().lower()
        if not status and not self.dry_run:
            try:
                probed = self.herdr.agent_get(pane_id)
                if isinstance(probed, dict):
                    agent_info = probed
                    st_raw = probed.get("agent_status") or probed.get("status")
                    if isinstance(st_raw, dict):
                        status = str(st_raw.get("state") or "").strip().lower()
                    elif st_raw:
                        status = str(st_raw).strip().lower()
            except Exception:
                pass

        if status == "working" and not force:
            return {"role": norm_role, "rotated": False, "reason": "agent_working", "pane_id": pane_id}
        if status == "blocked" and not force:
            return {"role": norm_role, "rotated": False, "reason": "agent_blocked", "pane_id": pane_id}

        quiet_s = self._hq_rotate_quiet_seconds()
        now_wall = time.time()
        if not force and quiet_s > 0.0:
            last_prompt_mono = self._singleton_last_prompt_at.get(norm_role, 0.0)
            if last_prompt_mono > 0.0 and (time.monotonic() - last_prompt_mono) < quiet_s:
                return {"role": norm_role, "rotated": False, "reason": "recent_prompt", "pane_id": pane_id}
            raw_status_ms = agent_info.get("status_ms") if isinstance(agent_info, Mapping) else None
            if isinstance(raw_status_ms, (int, float)) and raw_status_ms > 0:
                if (now_wall - float(raw_status_ms) / 1000.0) < quiet_s:
                    return {
                        "role": norm_role,
                        "rotated": False,
                        "reason": "status_recently_changed",
                        "pane_id": pane_id,
                    }

        metrics = self._singleton_context_metrics(norm_role, pane_id, agent_info, now=now_wall)
        effective_min_ctx = (
            max(0, int(min_context_tokens))
            if min_context_tokens is not None
            else (
                0
                if force
                else (
                    self._hq_rotate_min_context_tokens()
                    if (if_due or reason == "scheduled_timer")
                    else 0
                )
            )
        )
        if effective_min_ctx > 0:
            ctx = metrics.get("context_tokens")
            if not isinstance(ctx, (int, float)) or isinstance(ctx, bool):
                return {
                    "role": norm_role,
                    "rotated": False,
                    "reason": "context_tokens_unknown",
                    "pane_id": pane_id,
                    **metrics,
                }
            if ctx < effective_min_ctx:
                return {
                    "role": norm_role,
                    "rotated": False,
                    "reason": f"context_tokens<{effective_min_ctx}",
                    "pane_id": pane_id,
                    **metrics,
                }
        if if_due:
            due, due_reason = self._is_singleton_rotation_due(metrics)
            if not due:
                return {"role": norm_role, "rotated": False, "reason": "not_due", "pane_id": pane_id, **metrics}
            effective_reason = due_reason
        else:
            effective_reason = reason

        if not force:
            tx_active, tx_reason = self._is_singleton_transcript_active(metrics, now=now_wall, quiet_seconds=quiet_s)
            if tx_active:
                return {"role": norm_role, "rotated": False, "reason": tx_reason, "pane_id": pane_id, **metrics}

        lock_name = f"hq_rotate:{norm_role}"
        lock_holder = f"pid:{os.getpid()}:{int(now_wall)}"
        existing_lock = self.ledger.lock_status(lock_name)
        if existing_lock and (now_wall - float(existing_lock.get("acquired_at") or 0.0)) >= HQ_ROTATE_LOCK_STALE_SECONDS:
            self.ledger.release_lock(lock_name, str(existing_lock.get("holder") or ""))
        if not self.ledger.acquire_lock(lock_name, lock_holder):
            return {"role": norm_role, "rotated": False, "reason": "rotation_in_progress", "pane_id": pane_id, **metrics}

        try:
            if not self.dry_run and not force:
                try:
                    fresh_agents = [a for a in self.herdr.agent_list() if isinstance(a, dict)]
                except Exception:
                    fresh_agents = []
                for ag in fresh_agents:
                    if str(ag.get("pane_id") or "") == pane_id or str(ag.get("name") or "").strip().lower() == norm_role:
                        live_st = str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
                        if live_st == "working":
                            return {"role": norm_role, "rotated": False, "reason": "agent_working", "pane_id": pane_id, **metrics}
                        if live_st == "blocked":
                            return {"role": norm_role, "rotated": False, "reason": "agent_blocked", "pane_id": pane_id, **metrics}
                        live_status_ms = ag.get("status_ms")
                        if quiet_s > 0.0 and isinstance(live_status_ms, (int, float)) and live_status_ms > 0:
                            if (time.time() - float(live_status_ms) / 1000.0) < quiet_s:
                                return {
                                    "role": norm_role,
                                    "rotated": False,
                                    "reason": "status_recently_changed",
                                    "pane_id": pane_id,
                                    **metrics,
                                }
                        break
                recheck_tx = self._read_agy_session_metrics(metrics.get("session_id"))
                tx_active2, tx_reason2 = self._is_singleton_transcript_active(
                    recheck_tx,
                    now=time.time(),
                    quiet_seconds=quiet_s,
                )
                if tx_active2:
                    return {"role": norm_role, "rotated": False, "reason": tx_reason2, "pane_id": pane_id, **metrics}

            if not self.dry_run and not self.herdr.pane_is_shell(pane_id):
                if not self.herdr.stop_pane_agent(pane_id):
                    return {"role": norm_role, "rotated": False, "reason": "stop_failed", "pane_id": pane_id, **metrics}

            sessions = self._read_hq_sessions()
            if norm_role in sessions:
                del sessions[norm_role]
                self._write_hq_sessions(sessions)
            self._session_label_cache.pop(pane_id, None)
            if not self.dry_run:
                try:
                    self.herdr.pane_set_label(pane_id, "factory.session", "")
                except Exception:
                    pass

            hq_dir = self.ledger.db_path.parent
            blocked = False
            replayed_lanes: list[str] = []
            if norm_role == "ceo":
                settings_path = self._write_ceo_settings(hq_dir)
                blocked, replayed_lanes = self._launch_ceo_in_pane(pane_id, settings_path, resume_session_id=None)
            else:
                settings_path = self._write_proactive_settings(hq_dir)
                blocked = self._launch_proactive_in_pane(pane_id, settings_path, resume_session_id=None)

            result: dict[str, Any] = {
                "role": norm_role,
                "rotated": True,
                "reason": effective_reason,
                "workspace_id": ws_id,
                "pane_id": pane_id,
                "old_session_id": metrics.get("session_id"),
                "context_tokens": metrics.get("context_tokens"),
                "turns": metrics.get("turns"),
                "age_seconds": metrics.get("age_seconds"),
                "blocked": blocked,
            }
            if replayed_lanes:
                result["replayed_lanes"] = replayed_lanes
            self.ledger.record_event("hq_agent_rotated", result)
            return result
        finally:
            self.ledger.release_lock(lock_name, lock_holder)

    def rotate_hq(
        self,
        *,
        role: str = "all",
        force: bool = False,
        if_due: bool = False,
        min_context_tokens: int | None = None,
        reason: str = "manual",
    ) -> dict[str, Any]:
        """Rotate `ceo`, `proactive`, or both in-place to fresh cold AGY sessions."""
        norm = role.strip().lower()
        if norm not in ("all", "ceo", "proactive"):
            raise ValueError(f"Unsupported role: {role!r}")
        roles = ("ceo", "proactive") if norm == "all" else (norm,)
        live_agents: list[dict[str, Any]] | None = None
        if not self.dry_run:
            try:
                live_agents = [a for a in self.herdr.agent_list() if isinstance(a, dict)]
            except Exception:
                live_agents = None
        results = [
            self.rotate_singleton_agent(
                r,
                force=force,
                if_due=if_due,
                min_context_tokens=min_context_tokens,
                reason=reason,
                live_agents=live_agents,
            )
            for r in roles
        ]
        return {"roles": results, "rotated_count": sum(1 for r in results if r.get("rotated"))}

    def _maybe_recover_singleton_agy_errors(
        self,
        live_agents: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Detect, persist, and auto-recover AGY eligibility or model errors on singleton ceo/proactive panes."""
        if self.dry_run or self.fleet_config.is_worker() or not self.herdr.is_inside_herdr():
            return []
        proactive_cfg = self._explicit_proactive_config or load_proactive_config()
        target_roles = ["ceo"]
        if proactive_cfg.enabled:
            target_roles.append("proactive")

        agent_by_role: dict[str, dict[str, Any]] = {}
        for ag in live_agents:
            if not isinstance(ag, dict):
                continue
            name = str(ag.get("name") or "").strip().lower()
            if name in ("ceo", "proactive"):
                agent_by_role[name] = ag

        probe_interval = self._env_float(
            "FACTORY_AGY_TRANSIENT_ERROR_PROBE_SECONDS",
            AGY_TRANSIENT_ERROR_PROBE_SECONDS,
            minimum=0.0,
        )
        max_attempts = self._env_int(
            "FACTORY_AGY_ELIGIBILITY_MAX_ATTEMPTS",
            AGY_ELIGIBILITY_MAX_ATTEMPTS,
            minimum=1,
        )
        cooldown_s = self._env_float(
            "FACTORY_AGY_ELIGIBILITY_COOLDOWN_SECONDS",
            AGY_ELIGIBILITY_COOLDOWN_SECONDS,
            minimum=0.0,
        )
        outcomes: list[dict[str, Any]] = []
        now_wall = time.time()
        now_mono = time.monotonic()

        for role in target_roles:
            ag = agent_by_role.get(role) or {}
            pane_id = (
                self._ceo_pane_id if role == "ceo" else self._proactive_pane_id
            ) or str(ag.get("pane_id") or "").strip() or None
            status = (
                self._last_ceo_status if role == "ceo" else self._proactive_live_status
            ) or str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
            status = str(status or "").strip().lower()
            if not pane_id:
                continue

            state = self._singleton_agy_error_state.setdefault(role, {})
            if status == "working":
                if state:
                    state.clear()
                    try:
                        self.ledger.resolve_alerts(
                            source=f"singleton_{role}_agy_error",
                            resolved_by=f"singleton_{role}_working",
                        )
                    except Exception:
                        pass
                continue

            probe_key = ("__singleton__", role, pane_id)
            if status not in ("error", "blocked"):
                last_probe = self._pane_transient_error_last_probe.get(probe_key)
                if probe_interval > 0.0 and last_probe is not None and (now_mono - last_probe) < probe_interval:
                    continue
                self._pane_transient_error_last_probe[probe_key] = now_mono

            try:
                recent = self.herdr.agent_read(pane_id, lines=40)
            except Exception:
                recent = ""
            model_det = _detect_pane_model_error(recent, pane_id=pane_id)
            elig_det = _detect_pane_eligibility_error(recent, pane_id=pane_id)
            if model_det is None and elig_det is None:
                last_err_at = state.get("last_at")
                if isinstance(last_err_at, (int, float)) and (now_wall - float(last_err_at)) >= 900.0:
                    state.clear()
                continue

            if elig_det is not None and elig_det.get("error_kind") == "eligibility_permanent":
                error_kind = "eligibility_permanent"
                err_sig = str(elig_det["err_sig"])
                excerpt = str(elig_det["excerpt"])
            elif model_det is not None:
                error_kind = "plan_model_not_specified"
                err_sig = str(model_det["err_sig"])
                excerpt = str(model_det["excerpt"])
            else:
                assert elig_det is not None
                error_kind = str(elig_det["error_kind"])
                err_sig = str(elig_det["err_sig"])
                excerpt = str(elig_det["excerpt"])

            expected_model = MODEL_CEO if role == "ceo" else proactive_cfg.model
            st = self._pane_agy_bootstrap_status(pane_id, expected_model=expected_model)
            st_for_log = dict(st)
            if error_kind.startswith("eligibility_"):
                st_for_log["eligibility_errors"] = max(1, int(st.get("eligibility_errors") or 0))
            if error_kind == "eligibility_network_error":
                st_for_log["network_timeouts"] = max(1, int(st.get("network_timeouts") or 0))
            alert_source = f"singleton_{role}_agy_error"

            if error_kind == "eligibility_permanent":
                if state.get("exhausted_sig") == err_sig:
                    continue
                state["exhausted_sig"] = err_sig
                state["last_sig"] = err_sig
                state["last_at"] = now_wall
                compact = " ".join(excerpt.split())[:140]
                msg = f"AGY permanent eligibility failure on singleton {role}: {compact}"[:240]
                self.ledger.record_event(
                    "singleton_agy_error_permanent",
                    {
                        "role": role,
                        "pane_id": pane_id,
                        "err_sig": err_sig,
                        "excerpt": excerpt,
                    },
                )
                self._record_agy_startup_error(
                    None,
                    role=role,
                    pane_id=pane_id,
                    error_kind="eligibility_permanent",
                    status_dict=st_for_log,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=1,
                    err_sig=err_sig,
                    excerpt=excerpt,
                    meta={"source": f"singleton_{role}_permanent"},
                )
                self.ledger.open_alert(
                    f"AGY eligibility error on {role}",
                    body=msg,
                    source=alert_source,
                    sound="error",
                )
                try:
                    self.herdr.notification_show(f"AGY eligibility error on {role}", body=msg, sound="error")
                except Exception:
                    pass
                outcomes.append({"role": role, "error_kind": error_kind, "action": "escalate_permanent"})
                continue

            attempts = int(state.get("attempts") or 0)
            last_at = state.get("last_at")
            if attempts > 0 and isinstance(last_at, (int, float)) and (now_wall - float(last_at)) < cooldown_s:
                continue
            if attempts >= max_attempts:
                if state.get("exhausted_sig") == err_sig:
                    continue
                state["exhausted_sig"] = err_sig
                state["last_sig"] = err_sig
                state["last_at"] = now_wall
                msg = (
                    f"AGY {error_kind} on singleton {role} persisted after {attempts} recovery attempt(s)"
                )[:240]
                self.ledger.record_event(
                    "singleton_agy_error_exhausted",
                    {
                        "role": role,
                        "pane_id": pane_id,
                        "error_kind": error_kind,
                        "attempts": attempts,
                        "err_sig": err_sig,
                        "excerpt": excerpt,
                    },
                )
                self._record_agy_startup_error(
                    None,
                    role=role,
                    pane_id=pane_id,
                    error_kind=error_kind,
                    status_dict=st_for_log,
                    expected_model=expected_model,
                    recovered=False,
                    attempts=attempts,
                    err_sig=err_sig,
                    excerpt=excerpt,
                    meta={"source": f"singleton_{role}_exhausted"},
                )
                self.ledger.open_alert(
                    f"AGY error persisted on {role}",
                    body=msg,
                    source=alert_source,
                    sound="error",
                )
                try:
                    self.herdr.notification_show(f"AGY error persisted on {role}", body=msg, sound="error")
                except Exception:
                    pass
                outcomes.append({"role": role, "error_kind": error_kind, "action": "exhausted", "attempts": attempts})
                continue

            next_attempt = attempts + 1
            pane_ready = bool(st.get("ready")) or not bool(st.get("log_readable"))
            resume_sid = (
                self._resolve_singleton_resume_session(role, pane_id=pane_id)
                if (next_attempt == 2 and error_kind == "eligibility_network_error")
                else None
            )
            if next_attempt == 1 and error_kind == "eligibility_network_error" and pane_ready:
                action = "reprompt"
            elif next_attempt == 2 and error_kind == "eligibility_network_error" and resume_sid:
                action = "respawn_resume"
            else:
                action = "rotate_cold"

            continue_prompt = (
                "Continue handling the previous FACTORY_EVENT or pending queue items that were interrupted by a transient AGY error."
                if role == "ceo"
                else "Continue handling the previous PROACTIVE_DIGEST or standby loop that was interrupted by a transient AGY error."
            )
            recovered = False
            err_msg: str | None = None
            try:
                if action == "reprompt":
                    if role == "ceo":
                        self._prepare_ceo_prompt(source="singleton_agy_recovery")
                    res = self.herdr.agent_prompt(role, continue_prompt, wait=False)
                    recovered = not (
                        isinstance(res, dict) and (res.get("started") is False or bool(res.get("skipped")))
                    )
                    if recovered:
                        self._record_singleton_prompt(role)
                    else:
                        err_msg = str(res.get("reason") or "prompt_not_started") if isinstance(res, dict) else "prompt_not_started"
                elif action == "respawn_resume":
                    lock_name = f"hq_rotate:{role}"
                    lock_holder = f"pid:{os.getpid()}:{int(now_wall)}"
                    existing_lock = self.ledger.lock_status(lock_name)
                    if (
                        existing_lock
                        and (now_wall - float(existing_lock.get("acquired_at") or 0.0)) >= HQ_ROTATE_LOCK_STALE_SECONDS
                    ):
                        self.ledger.release_lock(lock_name, str(existing_lock.get("holder") or ""))
                    if not self.ledger.acquire_lock(lock_name, lock_holder):
                        err_msg = "rotation_in_progress"
                    else:
                        try:
                            stopped = True
                            if not self.herdr.pane_is_shell(pane_id):
                                stopped = bool(self.herdr.stop_pane_agent(pane_id))
                            if not stopped:
                                err_msg = "stop_failed"
                            else:
                                hq_dir = self.ledger.db_path.parent
                                if role == "ceo":
                                    settings_path = self._write_ceo_settings(hq_dir)
                                    blocked, _replayed = self._launch_ceo_in_pane(
                                        pane_id, settings_path, resume_session_id=resume_sid
                                    )
                                else:
                                    settings_path = self._write_proactive_settings(hq_dir)
                                    blocked = self._launch_proactive_in_pane(
                                        pane_id, settings_path, resume_session_id=resume_sid
                                    )
                                if blocked:
                                    err_msg = "launch_blocked"
                                else:
                                    if role == "ceo":
                                        self._prepare_ceo_prompt(source="singleton_agy_recovery_resume")
                                    res = self.herdr.agent_prompt(role, continue_prompt, wait=False)
                                    recovered = not (
                                        isinstance(res, dict)
                                        and (res.get("started") is False or bool(res.get("skipped")))
                                    )
                                    if recovered:
                                        self._record_singleton_prompt(role)
                                    else:
                                        err_msg = "prompt_not_started"
                        finally:
                            self.ledger.release_lock(lock_name, lock_holder)
                else:
                    rot = self.rotate_singleton_agent(
                        role,
                        force=True,
                        reason=f"agy_{error_kind}",
                        live_agents=live_agents,
                    )
                    recovered = bool(rot.get("rotated")) and not bool(rot.get("blocked"))
                    if not recovered:
                        err_msg = str(rot.get("reason") or ("launch_blocked" if rot.get("blocked") else "rotate_failed"))
            except Exception as exc:
                err_msg = str(exc)
                recovered = False

            state["attempts"] = next_attempt
            state["last_at"] = now_wall
            state["last_sig"] = err_sig
            if action in ("respawn_resume", "rotate_cold"):
                self._pane_transient_error_last_probe.pop(probe_key, None)

            self.ledger.record_event(
                "singleton_agy_error_recovered" if recovered else "singleton_agy_error_recovery_failed",
                {
                    "role": role,
                    "pane_id": pane_id,
                    "error_kind": error_kind,
                    "action": action,
                    "attempts": next_attempt,
                    "err_sig": err_sig,
                    **({"error": err_msg} if err_msg else {}),
                },
            )
            self._record_agy_startup_error(
                None,
                role=role,
                pane_id=pane_id,
                error_kind=error_kind,
                status_dict=st_for_log,
                expected_model=expected_model,
                recovered=recovered,
                attempts=next_attempt,
                err_sig=err_sig,
                excerpt=excerpt,
                meta={
                    "source": f"singleton_{role}_recovery",
                    "action": action,
                    **({"error": err_msg} if err_msg else {}),
                },
            )
            if recovered:
                try:
                    self.ledger.resolve_alerts(source=alert_source, resolved_by=f"singleton_{role}_agy_recovered")
                except Exception:
                    pass
                if role == "ceo" and status in ("blocked", "error"):
                    self._last_ceo_status = "idle"
                elif role == "proactive" and status in ("blocked", "error"):
                    self._proactive_live_status = "idle"
            outcomes.append(
                {
                    "role": role,
                    "error_kind": error_kind,
                    "action": action,
                    "recovered": recovered,
                    "attempts": next_attempt,
                }
            )
        return outcomes

    def _maybe_auto_rotate_singletons(self, live_agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if (
            self.dry_run
            or self.fleet_config.is_worker()
            or not self.herdr.is_inside_herdr()
            or not self._auto_rotate_hq_enabled()
        ):
            return []
        mono_now = time.monotonic()
        if self._hq_rotate_last_check > 0.0 and (mono_now - self._hq_rotate_last_check) < HQ_ROTATE_CHECK_INTERVAL_S:
            return []
        self._hq_rotate_last_check = mono_now

        proactive_cfg = self._explicit_proactive_config or load_proactive_config()
        target_roles = ["ceo"]
        if proactive_cfg.enabled:
            target_roles.append("proactive")

        fresh_agents: list[dict[str, Any]] = live_agents
        try:
            probed_agents = self.herdr.agent_list()
            if isinstance(probed_agents, list):
                fresh_agents = [a for a in probed_agents if isinstance(a, dict)]
        except Exception:
            fresh_agents = live_agents

        outcomes: list[dict[str, Any]] = []
        for role in target_roles:
            last_try = self._hq_rotate_last_attempt.get(role, 0.0)
            if last_try > 0.0 and (mono_now - last_try) < HQ_ROTATE_COOLDOWN_S:
                continue
            res = self.rotate_singleton_agent(
                role,
                force=False,
                if_due=True,
                reason="auto_threshold",
                live_agents=fresh_agents,
            )
            reason_str = str(res.get("reason") or "")
            if res.get("rotated") or (
                reason_str
                not in (
                    "not_due",
                    "not_running",
                    "context_tokens_unknown",
                    "recent_prompt",
                    "status_recently_changed",
                    "transcript_running",
                    "transcript_mid_tool_loop",
                    "rotation_in_progress",
                )
                and not reason_str.startswith("context_tokens<")
                and not reason_str.startswith("transcript_")
            ):
                self._hq_rotate_last_attempt[role] = mono_now
            outcomes.append(res)
        return outcomes

    def _handle_ceo_blocked_transition(self, ceo_pane: str | None, ceo_blocked: bool) -> None:
        if ceo_blocked and not self._ceo_blocked_notified:
            raw_output = ""
            try:
                raw_output = self.herdr.agent_read("ceo", lines=25)
            except Exception:
                raw_output = ""
            kind, msg = self._pane_blocked_details.get(ceo_pane, (None, None)) if ceo_pane else (None, None)
            parsed = parse_permission_prompt(raw_output, status_kind=kind, status_msg=msg, role="ceo")
            is_perm = str(kind or "").strip().lower() == "permission" or bool(parsed.get("is_physical_permission"))
            detail = (
                str(parsed.get("excerpt") or "")
                if is_perm
                else summarize_blocked_pane_output(raw_output)
            ) or "CEO pane in factory-hq is blocked waiting for input"
            self._ceo_blocked_notified = True
            self._ceo_blocked_is_permission = is_perm
            if is_perm:
                hq_ws = ""
                try:
                    ws_id, _ = self._find_existing_hq()
                    hq_ws = ws_id or ""
                except Exception:
                    hq_ws = ""
                try:
                    self.ledger.open_permission_request(
                        role="ceo",
                        pane_id=ceo_pane or "ceo",
                        agent_name="ceo",
                        workspace_id=hq_ws,
                        space_name="factory-hq",
                        prompt_kind=str(parsed.get("prompt_kind") or "permission"),
                        tool_kind=str(parsed.get("tool_kind") or "command"),
                        requested_action=str(parsed.get("requested_action") or detail),
                        normalized_pattern=str(parsed.get("normalized_pattern") or ""),
                        suggested_rule=str(parsed.get("suggested_rule") or ""),
                        bypass_sandbox=bool(parsed.get("bypass_sandbox")),
                        excerpt=detail,
                    )
                except Exception:
                    pass
                try:
                    self.herdr.notification_show(
                        "Permission needed: Factory HQ CEO",
                        body=detail,
                        sound="permission",
                        space_name="factory-hq",
                        pane_id=ceo_pane,
                    )
                except Exception:
                    pass
                self.ledger.open_alert(
                    "Permission needed: Factory HQ CEO",
                    body=detail,
                    source="ceo_permission",
                    sound="permission",
                    dedupe_key="hq:ceo_permission",
                )
            else:
                try:
                    self.herdr.notification_show(
                        "Factory HQ chat needs input",
                        body=detail,
                        sound="request",
                        space_name="factory-hq",
                        pane_id=ceo_pane,
                    )
                except Exception:
                    pass
                self.ledger.open_alert(
                    "Factory HQ CEO blocked on input",
                    body=detail or "CEO pane is blocked awaiting permission/input",
                    source="ceo_blocked",
                    sound="request",
                    dedupe_key="hq:ceo_blocked",
                )
            self.ledger.record_event(
                "ceo_blocked",
                {
                    "pane_id": ceo_pane,
                    "detail": detail,
                    "is_permission": is_perm,
                    "normalized_pattern": str(parsed.get("normalized_pattern") or "") if is_perm else "",
                },
            )
        elif not ceo_blocked and self._ceo_blocked_notified:
            was_perm = self._ceo_blocked_is_permission
            self._ceo_blocked_notified = False
            self._ceo_blocked_is_permission = False
            if was_perm or self.ledger.list_permission_requests(open_only=True, role="ceo"):
                raw_after = ""
                if not self.dry_run:
                    try:
                        raw_after = self.herdr.agent_read("ceo", lines=15)
                    except Exception:
                        raw_after = ""
                outcome = infer_resolution_outcome(raw_after, next_status="working")
                try:
                    self.ledger.resolve_permission_requests(role="ceo", outcome=outcome)
                except Exception:
                    pass
                self.ledger.resolve_alerts(dedupe_key="hq:ceo_permission", source="ceo_permission", resolved_by="ceo_unblocked")
            self.ledger.resolve_alerts(dedupe_key="hq:ceo_blocked", source="ceo_blocked", resolved_by="ceo_unblocked")
            self.ledger.record_event("ceo_unblocked", {"pane_id": ceo_pane, "was_permission": was_perm})

    def _handle_proactive_blocked_transition(self, proactive_pane: str | None, proactive_status: str | None) -> None:
        proactive_blocked = proactive_status == "blocked"
        if proactive_blocked and not self._proactive_blocked_notified:
            raw_output = ""
            if not self.dry_run:
                try:
                    raw_output = self.herdr.agent_read(proactive_pane or "proactive", lines=25)
                except Exception:
                    raw_output = ""
            kind, msg = self._pane_blocked_details.get(proactive_pane, (None, None)) if proactive_pane else (None, None)
            parsed = parse_permission_prompt(raw_output, status_kind=kind, status_msg=msg, role="proactive")
            is_perm = str(kind or "").strip().lower() == "permission" or bool(parsed.get("is_physical_permission"))
            detail = (
                str(parsed.get("excerpt") or "")
                if is_perm
                else summarize_blocked_pane_output(raw_output, fallback="Proactive pane is blocked waiting for input")
            ) or "Proactive pane is blocked waiting for input"
            self._proactive_blocked_notified = True
            self._proactive_blocked_is_permission = is_perm
            if is_perm:
                pro_ws = ""
                try:
                    ws_id, _ = self._find_existing_proactive()
                    pro_ws = ws_id or ""
                except Exception:
                    pro_ws = ""
                try:
                    self.ledger.open_permission_request(
                        role="proactive",
                        pane_id=proactive_pane or "proactive",
                        agent_name="proactive",
                        workspace_id=pro_ws,
                        space_name="factory-proactive",
                        prompt_kind=str(parsed.get("prompt_kind") or "permission"),
                        tool_kind=str(parsed.get("tool_kind") or "command"),
                        requested_action=str(parsed.get("requested_action") or detail),
                        normalized_pattern=str(parsed.get("normalized_pattern") or ""),
                        suggested_rule=str(parsed.get("suggested_rule") or ""),
                        bypass_sandbox=bool(parsed.get("bypass_sandbox")),
                        excerpt=detail,
                    )
                except Exception:
                    pass
                try:
                    self.herdr.notification_show(
                        "Permission needed: Factory Proactive",
                        body=detail,
                        sound="permission",
                        space_name="factory-proactive",
                        pane_id=proactive_pane,
                    )
                except Exception:
                    pass
                self.ledger.open_alert(
                    "Permission needed: Factory Proactive",
                    body=detail,
                    source="proactive_permission",
                    sound="permission",
                    dedupe_key="hq:proactive_permission",
                )
        elif not proactive_blocked and self._proactive_blocked_notified:
            was_perm = self._proactive_blocked_is_permission
            self._proactive_blocked_notified = False
            self._proactive_blocked_is_permission = False
            if was_perm or self.ledger.list_permission_requests(open_only=True, role="proactive"):
                raw_after = ""
                if not self.dry_run:
                    try:
                        raw_after = self.herdr.agent_read(proactive_pane or "proactive", lines=15)
                    except Exception:
                        raw_after = ""
                outcome = infer_resolution_outcome(raw_after, next_status=proactive_status)
                try:
                    self.ledger.resolve_permission_requests(role="proactive", outcome=outcome)
                except Exception:
                    pass
                self.ledger.resolve_alerts(
                    dedupe_key="hq:proactive_permission",
                    source="proactive_permission",
                    resolved_by="proactive_unblocked",
                )

    def _handle_ceo_state_transitions(self, ceo_pane: str | None, ceo_status: str | None) -> None:
        ceo_blocked = ceo_status == "blocked"
        self._handle_ceo_blocked_transition(ceo_pane, ceo_blocked)
        if ceo_status in ("idle", "blocked", "done"):
            self._ceo_settled_at = time.time()
        elif ceo_status == "working":
            if self._last_ceo_status in ("idle", "blocked", "done"):
                consumed_cross_proc = self._consume_cross_process_ceo_prompt()
                if self._ignore_next_ceo_reply_clear:
                    self._ignore_next_ceo_reply_clear = False
                elif consumed_cross_proc or self._ceo_last_prompt_is_programmatic():
                    pass
                else:
                    self.ledger.resolve_alerts(
                        hq_only=True,
                        source="ceo_notify",
                        resolved_by="ceo_reply",
                        created_before=self._ceo_settled_at,
                    )
                self._ceo_settled_at = None
            else:
                self._ignore_next_ceo_reply_clear = False
        if ceo_status is not None:
            self._last_ceo_status = ceo_status

    def _find_remote_lane_for_escalation(
        self,
        *,
        target: str | None,
        haystack: str,
    ) -> tuple[str, LaneRecord] | None:
        if not self.fleet_config.is_master():
            return None
        snaps = list(self._fleet_snapshots)
        if not snaps and not self.dry_run and not getattr(self.herdr, "dry_run", False):
            try:
                poll_cfg = replace(self.fleet_config, poll_timeout_s=min(float(self.fleet_config.poll_timeout_s), 5.0))
                snaps = collect_fleet_snapshots(
                    poll_cfg,
                    include_beads=False,
                    include_skills=False,
                    include_tokens=False,
                    hc_binary=self.herdr.hc_binary,
                )
            except Exception:
                snaps = []
        remote_lanes: list[tuple[str, LaneRecord]] = []
        for snap in snaps:
            if not snap.ok:
                continue
            for rlane in snap.lanes:
                if rlane.status not in ("DONE", "CLEANED", "CANCELLED") or is_cleanup_hold(rlane):
                    remote_lanes.append((snap.machine, rlane))
        if target:
            for snap_machine, rlane in remote_lanes:
                _, raw_id = split_machine_key(rlane.lane_id)
                if target in (rlane.lane_id, raw_id, rlane.issue_id):
                    return (snap_machine, rlane)
            return None
        matches: list[tuple[str, LaneRecord]] = []
        for snap_machine, rlane in remote_lanes:
            _, raw_id = split_machine_key(rlane.lane_id)
            tokens = [tok for tok in (rlane.lane_id, raw_id, rlane.issue_id) if tok]
            if any(
                re.search(rf"(?<![A-Za-z0-9_-]){re.escape(tok)}(?![A-Za-z0-9_-])", haystack)
                for tok in tokens
            ):
                matches.append((snap_machine, rlane))
        if len(matches) == 1:
            return matches[0]
        return None

    def record_escalation(
        self,
        title: str,
        *,
        body: str | None = None,
        sound: str | None = None,
        lane_id: str | None = None,
        source: str = "ceo_notify",
        issue_id: str = "",
        repo: str = "",
        repo_path: str = "",
        machine: str = "",
        dedupe_key: str = "",
    ) -> dict[str, Any]:
        """Record a human-attention alert, optionally binding and escalating a matching active lane."""
        body = normalize_decision_text(body) if body else body
        active_lanes = self.ledger.list_lanes(active_only=True)
        matched_lane: LaneRecord | None = None
        matched_remote: tuple[str, LaneRecord] | None = None
        resolved_lane_id: str | None = None
        haystack = f"{title}\n{body or ''}"

        if lane_id is not None and lane_id.strip():
            target = lane_id.strip()
            for lane in active_lanes:
                if target in (lane.lane_id, lane.issue_id):
                    matched_lane = lane
                    resolved_lane_id = lane.lane_id
                    break
            if matched_lane is None:
                found = self.find_lane(target)
                if found is not None:
                    matched_lane = found
                    resolved_lane_id = found.lane_id
                else:
                    matched_remote = self._find_remote_lane_for_escalation(target=target, haystack=haystack)
                    resolved_lane_id = matched_remote[1].lane_id if matched_remote is not None else target
        else:
            candidates: list[LaneRecord] = []
            for lane in active_lanes:
                tokens = [tok for tok in (lane.lane_id, lane.issue_id) if tok]
                if any(
                    re.search(rf"(?<![A-Za-z0-9_-]){re.escape(tok)}(?![A-Za-z0-9_-])", haystack)
                    for tok in tokens
                ):
                    candidates.append(lane)
            if len(candidates) == 1:
                matched_lane = candidates[0]
                resolved_lane_id = matched_lane.lane_id
            elif not candidates:
                matched_remote = self._find_remote_lane_for_escalation(target=None, haystack=haystack)
                if matched_remote is not None:
                    resolved_lane_id = matched_remote[1].lane_id

        parsed_issue, parsed_repo = self.ledger._parse_alert_bead_ref(body, title=title)
        remote_lane_obj = matched_remote[1] if matched_remote is not None else None
        if matched_remote is not None and not machine:
            machine = matched_remote[0]
        eff_issue = (
            issue_id
            or parsed_issue
            or (matched_lane.issue_id if matched_lane is not None else "")
            or (remote_lane_obj.issue_id if remote_lane_obj is not None else "")
        ).strip()
        eff_repo = (
            repo
            or parsed_repo
            or (matched_lane.repo_name if matched_lane is not None else "")
            or (remote_lane_obj.repo_name if remote_lane_obj is not None else "")
        ).strip()
        eff_repo_path = (
            repo_path
            or (matched_lane.repo_root if matched_lane is not None else "")
            or (remote_lane_obj.repo_root if remote_lane_obj is not None else "")
        ).strip()
        if eff_issue and not eff_repo_path:
            try:
                for kw_item in self.ledger.list_kube_watch_items(status="open"):
                    if kw_item.bead_id == eff_issue and kw_item.repo_root:
                        eff_repo_path = kw_item.repo_root
                        eff_repo = eff_repo or kw_item.repo_name
                        break
            except Exception:
                pass
        if eff_issue and not eff_repo_path:
            try:
                for prop in self.ledger.list_proactive_proposals(status=None, limit=200):
                    if prop.issue_id == eff_issue and prop.repo_path:
                        eff_repo_path = prop.repo_path
                        eff_repo = eff_repo or prop.repo
                        break
            except Exception:
                pass
        eff_dedupe = (dedupe_key or "").strip()
        if not eff_dedupe and eff_repo and eff_issue:
            eff_dedupe = f"{eff_repo}:{eff_issue}"
        elif not eff_dedupe and eff_issue:
            eff_dedupe = eff_issue

        alert, created = self.ledger.open_alert(
            title,
            body=body,
            lane_id=resolved_lane_id,
            source=source,
            sound=sound,
            issue_id=eff_issue,
            repo=eff_repo,
            repo_path=eff_repo_path,
            machine=machine,
            dedupe_key=eff_dedupe,
        )
        if matched_lane is not None and matched_lane.status in ("NEEDS_CEO", "BLOCKED_LANE", "RUN", "AWAIT_INTAKE"):
            fdir = Path(matched_lane.worktree_path) / FACTORY_DIR_NAME
            has_blocker = (fdir / "blocker.json").is_file()
            is_intake_wait = (
                matched_lane.stage == "plan"
                and (fdir / "intake_questions.json").is_file()
                and not has_blocker
                and not (fdir / "plan.md").is_file()
            ) or (matched_lane.status == "AWAIT_INTAKE" and not has_blocker)
            next_status = "AWAIT_INTAKE" if is_intake_wait else "NEEDS_USER"
            updates: dict[str, Any] = {"status": next_status, "ceo_wake_pending": 0, "ceo_wake_retries": 0}
            if not matched_lane.blocker_summary or matched_lane.blocker_summary == _GENERIC_INTAKE_SUMMARY:
                summary_src = (body or title).strip()
                updates["blocker_summary"] = summary_src[:240]
            if created:
                updates["human_escalations"] = int(matched_lane.human_escalations or 0) + 1
            self.ledger.update_lane(matched_lane.lane_id, **updates)
            self._drop_ceo_inbox_lane(matched_lane.lane_id)
        elif matched_lane is not None and is_cleanup_hold(matched_lane) and created:
            self.ledger.update_lane(
                matched_lane.lane_id,
                human_escalations=int(matched_lane.human_escalations or 0) + 1,
            )

        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return {
            "alert_id": alert.alert_id,
            "created": created,
            "lane_id": resolved_lane_id,
            "alert": alert.to_dict(),
        }

    def ack_alerts(
        self,
        *,
        alert_id: str | None = None,
        lane_id: str | None = None,
        issue_id: str | None = None,
        all_open: bool = False,
        resolved_by: str = "manual_ack",
    ) -> dict[str, Any]:
        """Resolve matching open human-attention alerts and refresh sidebar badges."""
        resolved_lane_id = lane_id
        if lane_id is not None:
            found = self.find_lane(lane_id)
            if found is not None:
                resolved_lane_id = found.lane_id
        open_before = self.ledger.list_alerts(open_only=True)
        matched_keys = [
            a.dedupe_key
            for a in open_before
            if (
                all_open
                or (alert_id is not None and a.alert_id == alert_id)
                or (resolved_lane_id is not None and a.lane_id == resolved_lane_id)
                or (issue_id is not None and a.issue_id == issue_id)
            )
            and a.dedupe_key
        ]
        count = self.ledger.resolve_alerts(
            alert_id=alert_id,
            lane_id=resolved_lane_id,
            issue_id=issue_id,
            all_open=all_open,
            resolved_by=resolved_by,
        )
        for dkey in matched_keys:
            self.ledger.resolve_proactive_proposals(dedupe_key=dkey, status="dismissed")
        if issue_id is not None:
            self.ledger.resolve_proactive_proposals(issue_id=issue_id, status="dismissed")
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return {
            "resolved": count,
            "alert_id": alert_id,
            "lane_id": resolved_lane_id,
            "issue_id": issue_id,
            "all_open": all_open,
        }

    def _reconcile_remote_lane_alerts(self, snapshots: Sequence[RemoteHostSnapshot]) -> int:
        open_alerts = self.ledger.list_alerts(open_only=True)
        if not open_alerts:
            return 0
        raw_counts: dict[str, int] = {}
        per_machine: dict[str, tuple[dict[str, LaneRecord], dict[str, LaneRecord]]] = {}
        for snap in snapshots:
            if not snap.ok:
                continue
            qual_map: dict[str, LaneRecord] = {}
            raw_map: dict[str, LaneRecord] = {}
            for rlane in snap.lanes:
                qual_map[rlane.lane_id] = rlane
                _, raw_id = split_machine_key(rlane.lane_id)
                raw_map[raw_id] = rlane
                raw_counts[raw_id] = raw_counts.get(raw_id, 0) + 1
            per_machine[snap.machine] = (qual_map, raw_map)

        resolved = 0
        for al in open_alerts:
            if not al.lane_id or al.source in LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES or al.source == "await_intake":
                continue
            matched: LaneRecord | None = None
            if al.machine and al.machine in per_machine:
                qual_map, raw_map = per_machine[al.machine]
                matched = qual_map.get(al.lane_id) or raw_map.get(al.lane_id)
            else:
                for qual_map, raw_map in per_machine.values():
                    if al.lane_id in qual_map:
                        matched = qual_map[al.lane_id]
                        break
                    if not al.machine and raw_counts.get(al.lane_id) == 1 and al.lane_id in raw_map:
                        matched = raw_map[al.lane_id]
                        break
            if matched is None:
                continue
            alert_ts = float(al.created_at or 0.0)
            lane_updated = float(matched.updated_at or 0.0)
            lane_completed = float(matched.completed_at or matched.updated_at or 0.0)
            if matched.status in ("CLEANED", "CANCELLED"):
                progressed = True
            elif al.source == "ceo_notify":
                # Preserve explicit CEO-escalated human decisions on DONE (uncleaned) lanes
                # and on RUN lanes that were already running before the alert was created.
                progressed = (
                    matched.status == "RUN"
                    and matched.stage != "done"
                    and lane_updated > alert_ts + 5.0
                )
            else:
                progressed = matched.status == "RUN" or (
                    matched.status == "DONE"
                    and not is_cleanup_hold(matched)
                    and al.source != "cleanup_hold"
                    and lane_completed > alert_ts
                )
            if progressed:
                resolved += self.ledger.resolve_alerts(
                    alert_id=al.alert_id,
                    resolved_by="remote_lane_progress",
                )
        return resolved

    def _poll_fleet_master(self, *, force: bool = False) -> list[RemoteHostSnapshot]:
        self._refresh_fleet_config()
        if self.dry_run or not self.fleet_config.is_master():
            return []
        mono_now = time.monotonic()

        # Harvest any completed background fleet poll first so main thread never blocks.
        harvested: list[RemoteHostSnapshot] | None = None
        if not force:
            with self._fleet_poll_lock:
                if self._fleet_poll_result is not None:
                    harvested = self._fleet_poll_result
                    self._fleet_poll_result = None
            if harvested is not None:
                self._apply_fleet_snapshots(harvested, mono_now=mono_now)

        poll_due = force or self._fleet_last_poll == 0.0 or (mono_now - self._fleet_last_poll) >= 20.0
        if not poll_due:
            return self._fleet_snapshots

        if force or self._fleet_last_poll == 0.0:
            self._fleet_last_poll = mono_now
            try:
                snapshots = collect_fleet_snapshots(
                    self.fleet_config,
                    include_beads=False,
                    include_skills=False,
                    include_tokens=False,
                    hc_binary=self.herdr.hc_binary,
                )
            except Exception:
                return self._fleet_snapshots
            self._apply_fleet_snapshots(snapshots, mono_now=mono_now)
            return snapshots

        # Non-blocking periodic background poll when we already have initial snapshots.
        if self._fleet_poll_thread is None or not self._fleet_poll_thread.is_alive():
            self._fleet_last_poll = mono_now
            cfg_copy = self.fleet_config
            hc_bin = self.herdr.hc_binary

            def _bg_poll() -> None:
                try:
                    snaps = collect_fleet_snapshots(
                        cfg_copy,
                        include_beads=False,
                        include_skills=False,
                        include_tokens=False,
                        hc_binary=hc_bin,
                    )
                except Exception:
                    return
                with self._fleet_poll_lock:
                    self._fleet_poll_result = snaps

            self._fleet_poll_thread = threading.Thread(target=_bg_poll, daemon=True)
            self._fleet_poll_thread.start()
        return self._fleet_snapshots

    def _auto_deploy_remote_releases(self, snapshots: list[RemoteHostSnapshot], *, mono_now: float) -> None:
        rel_cfg = self.releases._get_releases_config()
        if not rel_cfg.auto_deploy_dev and not rel_cfg.auto_deploy_prod:
            return
        for snap in snapshots:
            if not snap.ok or not snap.releases:
                continue
            latest_by_repo: dict[tuple[str, str], Any] = {}
            for rel in snap.releases:
                if rel.status != "await_deploy_approval":
                    continue
                rkey = (
                    (rel.repo_name or "").strip(),
                    (rel.base_branch or "main").strip() or "main",
                )
                prev = latest_by_repo.get(rkey)
                if prev is None or float(rel.created_at or 0.0) > float(prev.created_at or 0.0):
                    latest_by_repo[rkey] = rel
            for rel in latest_by_repo.values():
                stage = rel.current_stage
                if stage is None or not (rel.tag or "").strip():
                    continue
                eligible, reason = should_auto_deploy_stage(rel, stage, rel_cfg)
                if not eligible:
                    continue
                last_sent = self._fleet_auto_deploy_cooldown.get(rel.release_id, 0.0)
                if last_sent and (mono_now - last_sent) < 120.0:
                    continue
                _, raw_rel_id = split_machine_key(rel.release_id)
                self._fleet_auto_deploy_cooldown[rel.release_id] = mono_now
                try:
                    res = run_remote_factory_json(
                        snap.machine,
                        ["release", "deploy", raw_rel_id],
                        hc_binary=self.herdr.hc_binary,
                        timeout_s=min(float(self.fleet_config.poll_timeout_s), 20.0),
                    )
                    self.ledger.record_event(
                        "fleet_release_auto_deployed",
                        {
                            "machine": snap.machine,
                            "release_id": raw_rel_id,
                            "repo_name": rel.repo_name,
                            "tag": rel.tag,
                            "stage": stage.get("name"),
                            "reason": reason,
                            "status": res.get("status") if isinstance(res, dict) else None,
                        },
                        lane_id=rel.lane_id,
                    )
                except Exception:
                    pass

    def _resolve_fleet_dotfiles_auto_sync_cooldown_s(self) -> float:
        raw_ap = os.environ.get("FACTORY_GIT_AUTO_PULL", "1").strip().lower()
        if raw_ap in ("0", "false", "no", "off"):
            return 0.0
        raw = os.environ.get("FACTORY_FLEET_DOTFILES_AUTO_SYNC_COOLDOWN_S", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return FLEET_DOTFILES_AUTO_SYNC_COOLDOWN_S

    def _maybe_auto_sync_worker_dotfiles(
        self,
        snap: RemoteHostSnapshot,
        *,
        prev_ok: bool | None,
        local_dotfiles_sha: str,
        mono_now: float,
    ) -> bool:
        cooldown_s = self._resolve_fleet_dotfiles_auto_sync_cooldown_s()
        if cooldown_s <= 0.0 or snap.role != "worker" or not snap.ok:
            return False
        reconnected = prev_ok is False
        sha_drifted = bool(local_dotfiles_sha and snap.dotfiles_sha and snap.dotfiles_sha != local_dotfiles_sha)
        if not reconnected and not sha_drifted:
            return False
        last_try = self._fleet_dotfiles_sync_cooldown.get(snap.machine)
        if last_try is not None and (mono_now - last_try) < cooldown_s:
            return False
        existing_thread = self._fleet_dotfiles_sync_threads.get(snap.machine)
        if existing_thread is not None and existing_thread.is_alive():
            return False
        self._fleet_dotfiles_sync_cooldown[snap.machine] = mono_now
        trigger_reason = "reconnected" if reconnected else "dotfiles_sha_drift"
        machine = snap.machine
        hc_binary = self.herdr.hc_binary

        def _bg_sync() -> None:
            try:
                from .fleet import _run_remote_sync_dotfiles

                res = _run_remote_sync_dotfiles(
                    machine,
                    pull=True,
                    dry_run=False,
                    hc_binary=hc_binary,
                    timeout_s=90.0,
                )
                self.ledger.record_event(
                    "fleet_worker_dotfiles_synced",
                    {
                        "machine": machine,
                        "reason": trigger_reason,
                        "ok": bool(res.get("ok")),
                        "pulled": bool(res.get("pulled")),
                        "head_sha": str(res.get("head_sha") or ""),
                        "error": str(res.get("error") or "")[:240],
                    },
                )
            except Exception as exc:
                try:
                    self.ledger.record_event(
                        "fleet_worker_dotfiles_synced",
                        {
                            "machine": machine,
                            "reason": trigger_reason,
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}"[:240],
                        },
                    )
                except Exception:
                    pass

        t = threading.Thread(
            target=_bg_sync,
            name=f"factory-fleet-dotfiles-sync-{machine}",
            daemon=True,
        )
        self._fleet_dotfiles_sync_threads[machine] = t
        t.start()
        return True

    def _apply_fleet_snapshots(self, snapshots: list[RemoteHostSnapshot], *, mono_now: float) -> None:
        self._fleet_snapshots = snapshots
        self._persist_master_fleet_discovery(snapshots)
        self._reconcile_remote_lane_alerts(snapshots)
        self._auto_deploy_remote_releases(snapshots, mono_now=mono_now)
        local_dotfiles_sha = ""
        if any(s.ok and s.role == "worker" and s.dotfiles_sha for s in snapshots):
            try:
                from .fleet import _local_dotfiles_head_sha

                local_dotfiles_sha = _local_dotfiles_head_sha()
            except Exception:
                local_dotfiles_sha = ""
        for snap in snapshots:
            prev_ok = self._fleet_last_ok.get(snap.machine)
            self._fleet_last_ok[snap.machine] = bool(snap.ok)
            if not snap.ok:
                continue
            self._maybe_auto_sync_worker_dotfiles(
                snap,
                prev_ok=prev_ok,
                local_dotfiles_sha=local_dotfiles_sha,
                mono_now=mono_now,
            )
            has_active_worker_lanes = any(
                ln.status not in ("DONE", "CLEANED", "CANCELLED", "HELD") for ln in snap.lanes
            )
            if (
                snap.role == "worker"
                and snap.watch_running is False
                and has_active_worker_lanes
                and (
                    snap.machine not in self._fleet_revive_cooldown
                    or (mono_now - self._fleet_revive_cooldown[snap.machine]) >= FLEET_WATCH_REVIVE_COOLDOWN_S
                )
            ):
                self._fleet_revive_cooldown[snap.machine] = mono_now
                try:
                    revive_res = run_remote_factory_json(
                        snap.machine,
                        ["up", "--worker"],
                        hc_binary=self.herdr.hc_binary,
                        timeout=min(float(self.fleet_config.poll_timeout_s), 15.0),
                    )
                    self.ledger.record_event(
                        "fleet_worker_watch_revived",
                        {"machine": snap.machine, "result": revive_res},
                    )
                except Exception:
                    pass
            if self._pending_ceo_session_replay is None:
                for pkt in snap.pending_ceo_packets:
                    wake_key = self._fleet_wake_key(snap.machine, pkt)
                    if wake_key in self._relayed_fleet_wake_keys:
                        continue
                    relayed_to_master = bool(pkt.get("relayed_to_master"))
                    relayed_at = pkt.get("relayed_at")
                    relayed_before_epoch = (
                        isinstance(relayed_at, (int, float))
                        and self._last_ceo_session_epoch_ts > 0.0
                        and float(relayed_at) < self._last_ceo_session_epoch_ts
                    )
                    enriched = self._clean_ceo_packet(pkt, machine=snap.machine)
                    if relayed_to_master and not relayed_before_epoch:
                        self._record_fleet_ceo_wake(
                            wake_key,
                            machine=snap.machine,
                            packet=enriched,
                            relayed_to_master=True,
                        )
                        continue
                    delivered, _detail = self._dispatch_or_queue_ceo_packet(
                        enriched,
                        lane_id=str(enriched.get("lane_id") or ""),
                        machine=snap.machine,
                        wake_key=wake_key,
                        is_fleet=True,
                    )
                    if delivered:
                        self._record_fleet_ceo_wake(
                            wake_key,
                            machine=snap.machine,
                            packet=enriched,
                        )
            for raw_delta in snap.pending_wiki_deltas:
                try:
                    payload = raw_delta.get("payload") if isinstance(raw_delta.get("payload"), dict) else raw_delta
                    normalized = validate_wiki_delta(
                        payload,
                        defaults={
                            "lane_id": str(raw_delta.get("lane_id") or ""),
                            "repo_name": str(raw_delta.get("repo_name") or ""),
                            "commit_sha": str(raw_delta.get("commit_sha") or ""),
                            "source_machine": snap.machine,
                        },
                    )
                    self.ledger.enqueue_wiki_delta(
                        normalized["receipt_id"],
                        normalized,
                        lane_id=normalized["lane_id"],
                        source_machine=normalized["source_machine"] or snap.machine,
                        repo_name=normalized["repo_name"],
                        commit_sha=normalized["commit_sha"],
                        title=normalized["title"],
                        status="pending",
                    )
                except Exception:
                    pass

    @staticmethod
    def _prereq_park_seconds() -> float:
        raw = os.environ.get("FACTORY_PREREQ_PARK_SECONDS", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return DEFAULT_PREREQ_PARK_SECONDS

    @staticmethod
    def _prereq_snooze_hours() -> float:
        raw = os.environ.get("FACTORY_PREREQ_SNOOZE_HOURS", "").strip()
        if raw:
            try:
                return max(0.25, float(raw))
            except ValueError:
                pass
        return DEFAULT_PREREQ_SNOOZE_HOURS

    def _maybe_park_prerequisite_plan_lane(
        self,
        lane: LaneRecord,
        *,
        fdir: Path,
        blocker: Any,
    ) -> LaneRecord | None:
        """Auto-park 0-diff `plan` lanes stuck in `NEEDS_USER` or stale `NEEDS_CEO` on external/cross-repo prerequisites."""
        if lane.stage != "plan" or (
            lane.status != "NEEDS_USER" and not (lane.status == "NEEDS_CEO" and lane.ceo_wakes >= 1)
        ):
            return None
        blocker_doc = blocker if isinstance(blocker, Mapping) else {}
        files_changed = blocker_doc.get("files_changed")
        if isinstance(files_changed, list) and any(str(f or "").strip() for f in files_changed):
            return None
        failure_text = str(blocker_doc.get("failure") or lane.blocker_summary or "").strip()
        if not failure_text or not _PREREQUISITE_BLOCKER_RE.search(failure_text):
            return None
        age_seconds = max(0.0, time.time() - float(lane.updated_at or lane.created_at or 0.0))
        if age_seconds < self._prereq_park_seconds():
            return None

        wt = Path(lane.worktree_path)
        if wt.exists() and (wt / ".git").exists():
            status_proc = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=all"],
                cwd=str(wt),
                capture_output=True,
                text=True,
                check=False,
            )
            dirty = [
                ln for ln in status_proc.stdout.splitlines()
                if ln.strip() and not ln[3:].strip().startswith(f"{FACTORY_DIR_NAME}/")
            ]
            if dirty:
                return None
            if (lane.base_sha or "").strip():
                head_proc = subprocess.run(
                    ["git", "rev-parse", "--verify", "HEAD"],
                    cwd=str(wt),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if head_proc.returncode == 0 and head_proc.stdout.strip() != lane.base_sha.strip():
                    return None

        short_reason = f"Prerequisite parked (0 diff): {failure_text[:160]}"
        cancelled = self.cancel_lane(
            lane.lane_id,
            reason=short_reason,
            category="prerequisite_parked",
        )
        snooze_hours = self._prereq_snooze_hours()
        canon_repo = canonical_repo_name(lane.repo_name, lane.repo_root, "")
        self.ledger.upsert_proactive_triage(
            dedupe_key=f"{canon_repo}:{lane.issue_id}",
            issue_id=lane.issue_id,
            repo=canon_repo,
            verdict="manual_decision",
            reason=short_reason,
            evidence=f"parked:{lane.lane_id}",
            snooze_until=time.time() + snooze_hours * 3600.0,
        )
        self.ledger.record_event(
            "lane_parked_prerequisite",
            {
                "lane_id": lane.lane_id,
                "issue_id": lane.issue_id,
                "reason": short_reason,
                "snooze_hours": snooze_hours,
            },
            lane_id=lane.lane_id,
        )
        if not self.dry_run:
            try:
                self.herdr.notification_show(
                    f"Parked prerequisite lane: {lane.lane_id}",
                    body=short_reason[:200],
                    sound="done",
                )
            except Exception:
                pass
        return cancelled

    def _resolve_lane_alerts(self, lane_id: str, *, resolved_by: str) -> int:
        return self.ledger.resolve_alerts(
            lane_id=lane_id,
            exclude_sources=LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES,
            resolved_by=resolved_by,
        )

    @staticmethod
    def _require_honcho_enabled() -> bool:
        return os.environ.get("FACTORY_REQUIRE_HONCHO", "").strip().lower() in ("1", "true", "yes", "on")

    def check_honcho_readiness(
        self,
        *,
        open_alert: bool = False,
        honcho_key_fn: Callable[[], bool] | None = None,
        honcho_plugin_fn: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Probe local Honcho MCP plugin + API key readiness and sync host alert state."""
        plugin_ok = bool(honcho_plugin_fn()) if honcho_plugin_fn is not None else has_honcho_plugin()
        key_ok = bool(honcho_key_fn()) if honcho_key_fn is not None else has_honcho_api_key()
        reasons: list[str] = []
        if not plugin_ok:
            reasons.append("missing_honcho_plugin")
        if not key_ok:
            reasons.append("missing_honcho_api_key")

        if not reasons:
            resolved = self.ledger.resolve_alerts(
                dedupe_key="host:honcho_not_configured",
                source="honcho_not_configured",
                resolved_by="honcho_configured",
            )
            return {
                "ok": True,
                "plugin_present": True,
                "key_present": True,
                "reasons": [],
                "alert_id": None,
                "alerts_resolved": resolved,
            }

        body_parts: list[str] = []
        if not plugin_ok:
            body_parts.append("AGY Honcho MCP plugin missing under ~/.gemini/config/plugins/honcho/ (run: stow --no-folding agy).")
        if not key_ok:
            body_parts.append("HONCHO_API_KEY is not configured (set it in 0600 ~/.config/factory/.env or ~/.honcho/config.json).")
        body = " ".join(body_parts)
        alert_id: str | None = None
        if open_alert:
            alert, created = self.ledger.open_alert(
                "Honcho memory not configured on host",
                body=body,
                source="honcho_not_configured",
                dedupe_key="host:honcho_not_configured",
            )
            alert_id = alert.alert_id
            if created:
                self.ledger.record_event("honcho_not_configured", {"reasons": reasons})
                if not self.dry_run:
                    try:
                        self.herdr.notification_show(
                            "Honcho memory not configured",
                            body=body[:200],
                            sound="error",
                        )
                    except Exception:
                        pass
        return {
            "ok": False,
            "plugin_present": plugin_ok,
            "key_present": key_ok,
            "reasons": reasons,
            "alert_id": alert_id,
            "detail": body,
        }

    def _enqueue_lane_wiki_delta(
        self,
        lane: LaneRecord,
        fdir: Path,
        delivery: dict[str, Any] | None,
    ) -> dict[str, Any]:
        delta_path = fdir / "wiki_delta.json"
        raw = read_json(delta_path)
        if not isinstance(raw, dict):
            err = f"Invalid JSON in {delta_path}"
            self.ledger.open_alert(
                f"Invalid wiki delta in {lane.lane_id}",
                source="wiki_delta_invalid",
                lane_id=lane.lane_id,
                body=err,
            )
            return {"error": err}
        commit_sha = str((delivery or {}).get("merge_commit_sha") or (delivery or {}).get("commit_sha") or "")
        try:
            normalized = validate_wiki_delta(
                raw,
                defaults={
                    "lane_id": lane.lane_id,
                    "repo_name": lane.repo_name,
                    "commit_sha": commit_sha,
                    "source_machine": self.fleet_config.resolved_host_name(),
                },
            )
            preflight_wiki_delta_markdown(normalized)
        except WikiValidationError as exc:
            err = str(exc)
            self.ledger.open_alert(
                f"Invalid wiki delta in {lane.lane_id}",
                source="wiki_delta_invalid",
                lane_id=lane.lane_id,
                body=err,
            )
            return {"error": err}

        is_worker = self.fleet_config.is_worker() and bool(self.fleet_config.master)
        initial_status = "pending_relay" if is_worker else "pending"
        rec, _ = self.ledger.enqueue_wiki_delta(
            normalized["receipt_id"],
            normalized,
            lane_id=normalized["lane_id"],
            source_machine=normalized["source_machine"],
            repo_name=normalized["repo_name"],
            commit_sha=normalized["commit_sha"],
            title=normalized["title"],
            status=initial_status,
        )
        if (
            is_worker
            and rec.status == "pending_relay"
            and self.fleet_config.master
            and not self.dry_run
            and not getattr(self.herdr, "dry_run", False)
        ):
            ok, _ = relay_wiki_delta_to_master(
                self.fleet_config.master,
                normalized,
                hc_binary=self.herdr.hc_binary,
            )
            if ok:
                updated = self.ledger.mark_wiki_queue_relayed(rec.receipt_id)
                if updated is not None:
                    rec = updated
        return {"receipt_id": rec.receipt_id, "queue_status": rec.status}

    def tick_wiki_hub(self, *, force: bool = False) -> dict[str, Any]:
        self._refresh_fleet_config()
        cfg = load_wiki_config()
        mono_now = time.monotonic()
        if self.fleet_config.is_worker() and self.fleet_config.master:
            if self.dry_run or getattr(self.herdr, "dry_run", False):
                pending = self.ledger.list_wiki_queue(status="pending_relay", limit=20)
                return {"ok": True, "action": "worker_relay", "relayed": 0, "pending": len(pending), "dry_run": True}
            if not force and self._wiki_last_relay > 0.0 and (mono_now - self._wiki_last_relay) < 30.0:
                return {"ok": True, "action": "relay_throttled"}
            self._wiki_last_relay = mono_now
            relayed = 0
            pending = self.ledger.list_wiki_queue(status="pending_relay", limit=20)
            for item in pending:
                ok, _ = relay_wiki_delta_to_master(
                    self.fleet_config.master,
                    item.payload,
                    hc_binary=self.herdr.hc_binary,
                )
                if ok:
                    self.ledger.mark_wiki_queue_relayed(item.receipt_id)
                    relayed += 1
            return {"ok": True, "action": "worker_relay", "relayed": relayed, "pending": len(pending) - relayed}

        sync_res: dict[str, Any] | None = None
        if force or self._wiki_last_sync == 0.0 or (mono_now - self._wiki_last_sync) >= cfg.sync_interval_s:
            self._wiki_last_sync = mono_now
            sync_res = ensure_wiki_hub_synced(cfg)
        proc_res = process_next_wiki_delta(self.ledger, cfg, ignore_backoff=force)
        return {"ok": bool(proc_res.get("ok")), "sync": sync_res, "process": proc_res}

    def recover(
        self,
        *,
        dry_run: bool = False,
        boot: bool = False,
        lane_id: str | None = None,
        skip_network_wait: bool = False,
        current_boot_id: str | None = None,
        network_probe_fn: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Idempotent post-reboot/manual recovery across locks, HQ panes, lanes, and proactive digests."""
        effective_dry_run = bool(dry_run or self.dry_run)
        boot_changed, cur_boot_id, prev_boot_id = detect_boot_transition(
            self.ledger,
            current_boot_id=current_boot_id,
        )
        if boot_changed and not effective_dry_run:
            self._boot_detected_mono = time.monotonic()
            self.ledger.record_event(
                "host_boot_detected",
                {
                    "boot_id": cur_boot_id,
                    "prev_boot_id": prev_boot_id,
                    "source": "boot_recover" if boot else "manual_recover",
                },
            )
            if cur_boot_id:
                self.ledger.set_runtime_meta("last_boot_id", cur_boot_id)
        elif prev_boot_id is None and cur_boot_id and not effective_dry_run:
            self.ledger.set_runtime_meta("last_boot_id", cur_boot_id)

        locks = self.ledger.list_locks()
        stale_locks: list[dict[str, Any]] = []
        cleared_locks: list[str] = []
        for lk in locks:
            lk_name = str(lk.get("name") or "")
            if not lk_name:
                continue
            if boot_changed:
                stale_locks.append(lk)
                if not effective_dry_run and self.ledger.delete_lock(lk_name):
                    cleared_locks.append(lk_name)

        hq_result: dict[str, Any] = {
            "skipped": True,
            "reason": "dry_run" if effective_dry_run else "unavailable",
        }
        if not effective_dry_run and self.herdr.is_inside_herdr():
            try:
                up_res = self.up(focus=False)
            except Exception as exc:
                up_res = {"error": f"{type(exc).__name__}: {exc}"}
            try:
                restore_res = self.restore_agents(lane_id=lane_id, include_hq=True, dry_run=False)
            except Exception as exc:
                restore_res = {"error": f"{type(exc).__name__}: {exc}"}
            hq_result = {"up": up_res, "restore": restore_res}

        network_wait: dict[str, Any] | None = None
        if boot and boot_changed and not skip_network_wait and not effective_dry_run:
            network_wait = wait_for_network_ready(probe_fn=network_probe_fn)

        statuses: dict[str, str] = {}
        if effective_dry_run:
            try:
                if self.herdr.is_inside_herdr():
                    for agent in self.herdr.agent_list() or ():
                        if not isinstance(agent, dict):
                            continue
                        pid = str(agent.get("pane_id") or "")
                        st = str(agent.get("agent_status") or agent.get("status") or "")
                        if pid and st:
                            statuses[pid] = st
            except Exception:
                statuses = {}
        else:
            try:
                statuses, _ceo_pane, _ceo_status = self._collect_herdr_agent_state()
            except Exception:
                statuses = {}

        try:
            wiki_receipts = {
                str(rec.receipt_id).strip()
                for rec in self.ledger.list_wiki_queue(limit=500)
                if getattr(rec, "receipt_id", None)
            }
        except Exception:
            wiki_receipts = set()

        lanes_to_check = self.ledger.list_lanes(active_only=True)
        if lane_id:
            lanes_to_check = [ln for ln in lanes_to_check if ln.lane_id == lane_id]

        lane_actions: list[dict[str, Any]] = []
        resumed_lanes: list[str] = []
        escalated_lanes: list[str] = []
        skipped_lanes: list[str] = []

        for lane in lanes_to_check:
            fdir = Path(lane.worktree_path) / FACTORY_DIR_NAME
            decision = classify_lane_for_boot_recovery(
                lane,
                fdir=fdir,
                agent_statuses=statuses,
                current_boot_id=cur_boot_id,
                wiki_queue_receipts=wiki_receipts,
            )
            action = str(decision.get("action") or "skip")
            if action == "resume":
                target_role = str(decision.get("target_role") or ("orch" if lane.orch_pane else "brain"))
                prompt_text = build_reboot_recovery_prompt(
                    cur_boot_id,
                    str(decision.get("stage") or lane.stage),
                    str(decision.get("next_action") or ""),
                )
                target_handle = _lane_prompt_target(lane, _agent_name(target_role, lane.lane_id))
                sent = False
                send_error: str | None = None
                if not effective_dry_run:
                    try:
                        self.herdr.agent_prompt(target_handle, prompt_text, wait=False)
                        sent = True
                    except Exception as exc:
                        send_error = f"{type(exc).__name__}: {exc}"
                    if sent:
                        meta = dict(lane.pipeline_meta or {})
                        meta["last_recovered_boot_id"] = cur_boot_id
                        self.ledger.update_lane(lane.lane_id, pipeline_meta=meta)
                        self.ledger.record_event(
                            "lane_boot_recovery",
                            {
                                "boot_id": cur_boot_id,
                                "action": "resume",
                                "reason": decision.get("reason"),
                                "stage": lane.stage,
                                "target_role": target_role,
                                "target_handle": target_handle,
                            },
                            lane_id=lane.lane_id,
                        )
                        resumed_lanes.append(lane.lane_id)
                decision["target_handle"] = target_handle
                decision["sent"] = sent
                if send_error:
                    decision["error"] = send_error
            elif action == "escalate_ceo":
                if not effective_dry_run:
                    meta = dict(lane.pipeline_meta or {})
                    meta["last_recovered_boot_id"] = cur_boot_id
                    reason = str(decision.get("reason") or "boot_recovery_escalate")
                    self.ledger.update_lane(
                        lane.lane_id,
                        status="NEEDS_CEO",
                        blocker_summary=f"boot_recovery:{reason}",
                        pipeline_meta=meta,
                    )
                    self.ledger.record_event(
                        "lane_boot_recovery",
                        {
                            "boot_id": cur_boot_id,
                            "action": "escalate_ceo",
                            "escalated": True,
                            "reason": reason,
                            "stage": lane.stage,
                        },
                        lane_id=lane.lane_id,
                    )
                    escalated_lanes.append(lane.lane_id)
            else:
                skipped_lanes.append(lane.lane_id)
            lane_actions.append(decision)

        proactive_reconcile = reconcile_interrupted_proactive_digests(
            self.ledger,
            current_boot_id=cur_boot_id,
            dry_run=effective_dry_run,
        )

        if not effective_dry_run:
            try:
                self._rehydrate_pending_ceo_wakes()
            except Exception:
                pass
            if cur_boot_id:
                self.ledger.set_runtime_meta("last_recovered_boot_id", cur_boot_id)
            if boot_changed:
                self.ledger.record_event(
                    "boot_recovery_summary",
                    {
                        "boot_id": cur_boot_id,
                        "prev_boot_id": prev_boot_id,
                        "cleared_locks": cleared_locks,
                        "resumed_lanes": resumed_lanes,
                        "escalated_lanes": escalated_lanes,
                        "skipped_lanes": skipped_lanes,
                        "aborted_proactive_digests": proactive_reconcile.get("aborted_count", 0),
                    },
                )

        return {
            "dry_run": effective_dry_run,
            "boot": bool(boot),
            "boot_changed": boot_changed,
            "boot_id": cur_boot_id,
            "prev_boot_id": prev_boot_id,
            "stale_locks": stale_locks,
            "cleared_locks": cleared_locks,
            "hq": hq_result,
            "network_wait": network_wait,
            "lanes": lane_actions,
            "resumed_lanes": resumed_lanes,
            "escalated_lanes": escalated_lanes,
            "skipped_lanes": skipped_lanes,
            "proactive_digests": proactive_reconcile,
        }

    def process_all(self) -> list[LaneRecord]:
        self._in_process_all = True
        self._ceo_dispatched_this_tick = False
        try:
            self._refresh_fleet_config()
            try:
                boot_changed_tick, _cur_boot, _prev_boot = detect_boot_transition(self.ledger)
            except Exception:
                boot_changed_tick = False
            if boot_changed_tick and self._boot_detected_mono is None:
                self._boot_detected_mono = time.monotonic()
            in_boot_grace = is_in_boot_network_grace(self._boot_detected_mono)
            statuses, ceo_pane, ceo_status = self._collect_herdr_agent_state()
            try:
                self._maybe_restore_dead_agent_panes(self._last_collected_agents)
            except Exception:
                pass
            try:
                singleton_recoveries = self._maybe_recover_singleton_agy_errors(self._last_collected_agents)
                if any(r.get("role") == "ceo" and r.get("recovered") for r in singleton_recoveries):
                    ceo_status = self._last_ceo_status
            except Exception:
                pass
            ceo_blocked = ceo_status == "blocked"
            self._handle_ceo_state_transitions(ceo_pane, ceo_status)
            self._handle_proactive_blocked_transition(self._proactive_pane_id, self._proactive_live_status)
            updated: list[LaneRecord] = []
            for lane in self.ledger.list_lanes(active_only=True):
                if lane.status == "HELD":
                    updated.append(self._maybe_auto_unhold_lane(lane))
                else:
                    proc = self.process_lane(lane, agent_statuses=statuses)
                    if proc.status == "NEEDS_CEO":
                        proc = self._maybe_retry_stale_needs_ceo(proc, ceo_status=ceo_status)
                    updated.append(proc)
            for lane in self.ledger.list_lanes(active_only=False):
                if lane.status == "DONE" and lane.stage == "done":
                    updated.append(self._process_done_cleanup(lane, agent_statuses=statuses))
                else:
                    self._done_idle_since.pop(lane.lane_id, None)
            if not in_boot_grace:
                try:
                    self.releases.tick_all()
                except Exception:
                    pass
                if not self.dry_run:
                    try:
                        self._maybe_auto_remediate_failed_releases()
                    except Exception:
                        pass
            if not self.dry_run and self.fleet_config.is_master():
                self._poll_fleet_master()
            try:
                has_active_release = any(
                    not is_release_settled(r)
                    for r in self.ledger.list_releases(active_only=True)
                ) or any(
                    snap.ok and any(not is_release_settled(r) for r in snap.releases)
                    for snap in self._fleet_snapshots
                )
                if has_active_release:
                    self._ensure_deployments_visible_for_release()
            except Exception:
                pass
            if not self.dry_run:
                try:
                    self._flush_pending_ceo_session_replay(ceo_status)
                except Exception:
                    pass
                try:
                    self._enqueue_pending_human_decisions()
                except Exception:
                    pass
                try:
                    self._rehydrate_pending_ceo_wakes()
                except Exception:
                    pass
                try:
                    self._flush_ceo_inbox(ceo_status)
                except Exception:
                    pass
                try:
                    self._flush_proactive_inbox(self._singleton_live_status("proactive"))
                except Exception:
                    pass
            if not self.dry_run and (self._explicit_agy_watch_config or load_agy_watch_config()).enabled:
                try:
                    self._maybe_kick_agy_watch_async()
                except Exception:
                    pass
            if not self.dry_run and (self._explicit_jev_watch_config or load_jev_watch_config()).enabled:
                try:
                    self._maybe_kick_jev_watch_async()
                except Exception:
                    pass
            if not self.dry_run and (self._explicit_thinker_watch_config or load_thinker_watch_config()).enabled:
                try:
                    self._maybe_kick_thinker_watch_async()
                except Exception:
                    pass
            if not self.dry_run and (
                self._explicit_niche_researcher_config or load_niche_researcher_config()
            ).enabled:
                try:
                    self._maybe_kick_niche_researcher_async()
                except Exception:
                    pass
            if not self.dry_run:
                try:
                    if self.async_slow_watchers:
                        self._maybe_kick_wiki_hub_async()
                    else:
                        self.tick_wiki_hub()
                except Exception:
                    pass
                if not in_boot_grace:
                    try:
                        if self.async_slow_watchers:
                            self._maybe_kick_git_freshness_async()
                    except Exception:
                        pass
            if not self.dry_run and not in_boot_grace and (self._explicit_kube_watch_config or load_kube_watch_config()).enabled:
                try:
                    if self.async_slow_watchers:
                        self._maybe_kick_kube_watch_async()
                    else:
                        self.tick_kube_watch()
                except Exception:
                    pass
            proactive_tick_ran = False
            if not self.dry_run and not in_boot_grace and (self._explicit_proactive_config or load_proactive_config()).enabled:
                try:
                    if self.async_slow_watchers:
                        self._maybe_kick_proactive_async()
                    else:
                        tick_res = self.tick_proactive()
                        proactive_tick_ran = not bool(tick_res.get("skipped"))
                except Exception:
                    pass
            if not self.dry_run and (self._explicit_dispatcher_config or load_dispatcher_config()).enabled:
                try:
                    if self.async_slow_watchers:
                        self._maybe_kick_dispatcher_async()
                    else:
                        self.tick_dispatcher()
                except Exception as exc:
                    self._record_async_watcher_error("dispatcher", f"{type(exc).__name__}: {exc}")
            if not self.dry_run and not proactive_tick_ran:
                try:
                    all_lanes_reconcile = list(self.ledger.list_lanes(active_only=False))
                    for snap in self._fleet_snapshots:
                        if snap.ok:
                            all_lanes_reconcile.extend(snap.lanes)
                    reconcile_stale_alerts(
                        ledger=self.ledger,
                        lanes=all_lanes_reconcile,
                        triage_records=self.ledger.list_proactive_triage(),
                    )
                except Exception:
                    pass
            try:
                self._maybe_auto_rotate_singletons(self._last_collected_agents)
            except Exception:
                pass
            if not self.dry_run:
                try:
                    self.reconcile_stale_permission_requests()
                except Exception:
                    pass
            self._publish_sidebar_stats(agent_statuses=statuses, ceo_blocked=ceo_blocked)
            return updated
        finally:
            self._in_process_all = False
            self._ceo_dispatched_this_tick = False

    def reconcile_stale_permission_requests(
        self,
        *,
        lanes: Sequence[LaneRecord] | None = None,
    ) -> int:
        """Resolve open permission requests whose lane is already CLEANED or CANCELLED."""
        if getattr(self.ledger, "read_only", False):
            return 0
        open_reqs = self.ledger.list_permission_requests(open_only=True)
        if not open_reqs:
            return 0
        lane_rows = list(lanes) if lanes is not None else self.ledger.list_lanes(active_only=False)
        closed_status_by_lane = {
            ln.lane_id: ln.status
            for ln in lane_rows
            if ln.status in ("CLEANED", "CANCELLED")
        }
        matched_lane_ids = sorted(
            {
                req.lane_id
                for req in open_reqs
                if req.lane_id and req.lane_id in closed_status_by_lane
            }
        )
        resolved_count = 0
        for lid in matched_lane_ids:
            outcome = "cancelled" if closed_status_by_lane[lid] == "CANCELLED" else "unknown"
            resolved_count += len(
                self.ledger.resolve_permission_requests(lane_id=lid, outcome=outcome)
            )
        return resolved_count

    def _teardown_lane_workspace_and_worktree(
        self,
        lane: LaneRecord,
        *,
        expected_source_sha: str | None = None,
        strict: bool = True,
        require_unmodified_head: bool = True,
    ) -> dict[str, Any]:
        """Close a lane's Herdr workspace and remove its worktree/branch when safe."""
        wt = Path(lane.worktree_path).resolve()
        cwd = Path.cwd().resolve()
        inside_wt = cwd == wt or wt in cwd.parents
        if inside_wt:
            if strict:
                raise RuntimeError("Refusing cleanup from inside the task worktree; run from factory-hq.")
            return {
                "workspace_closed": False,
                "worktree_removed": False,
                "branch_deleted": False,
                "retained_reason": "inside_worktree",
            }

        workspace_closed = False
        if lane.workspace_id:
            try:
                self.herdr.workspace_close(lane.workspace_id)
                workspace_closed = True
            except Exception:
                pass

        self.ledger.release_lock("wiki", lane.lane_id)

        repo_root = Path(lane.repo_root)
        worktree_removed = False
        retained_reason: str | None = None
        if wt.exists():
            is_git_wt = (wt / ".git").exists()
            if not is_git_wt and not strict:
                retained_reason = "not_a_git_worktree"
            else:
                status = subprocess.run(
                    ["git", "status", "--porcelain", "--untracked-files=all"],
                    cwd=str(wt),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                dirty = [
                    ln for ln in status.stdout.splitlines()
                    if ln.strip() and not ln[3:].strip().startswith(f"{FACTORY_DIR_NAME}/")
                ]
                if dirty:
                    if strict:
                        raise RuntimeError(f"Refusing cleanup: worktree has dirty/untracked files: {dirty[:5]}")
                    retained_reason = "dirty_worktree"
                elif require_unmodified_head and not (lane.base_sha or "").strip():
                    retained_reason = "missing_base_sha"
                elif require_unmodified_head:
                    head_proc = subprocess.run(
                        ["git", "rev-parse", "--verify", "HEAD"],
                        cwd=str(wt),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if head_proc.returncode == 0 and head_proc.stdout.strip() != lane.base_sha.strip():
                        retained_reason = "unmerged_commits"

                if retained_reason is None and repo_root.is_dir():
                    _cleanup_factory_dir_preserving_tracked(wt, lane.lane_id)
                    rm_proc = subprocess.run(
                        ["git", "worktree", "remove", str(wt)],
                        cwd=str(repo_root),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rm_proc.returncode != 0:
                        if strict:
                            raise RuntimeError(f"git worktree remove failed: {rm_proc.stderr.strip()}")
                        retained_reason = f"worktree_remove_failed: {rm_proc.stderr.strip()}"
                    else:
                        worktree_removed = True

        branch_deleted = False
        if retained_reason is None and lane.branch and repo_root.is_dir():
            ref_name = f"refs/heads/{lane.branch}"
            ref_check = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", ref_name],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            if ref_check.returncode == 0:
                current_sha = ref_check.stdout.strip()
                guard_sha = expected_source_sha or current_sha
                if expected_source_sha and current_sha != expected_source_sha:
                    if strict:
                        raise RuntimeError(
                            f"Branch {lane.branch} moved ({current_sha} != {expected_source_sha}); refusing deletion."
                        )
                    retained_reason = "branch_moved"
                elif require_unmodified_head and not (lane.base_sha or "").strip():
                    retained_reason = "missing_base_sha"
                elif require_unmodified_head and current_sha != lane.base_sha.strip():
                    retained_reason = "unmerged_commits"
                else:
                    del_proc = subprocess.run(
                        ["git", "update-ref", "-d", ref_name, guard_sha],
                        cwd=str(repo_root),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if del_proc.returncode != 0:
                        if strict:
                            raise RuntimeError(f"git update-ref -d failed: {del_proc.stderr.strip()}")
                        retained_reason = f"branch_delete_failed: {del_proc.stderr.strip()}"
                    else:
                        branch_deleted = True

        return {
            "workspace_closed": workspace_closed,
            "worktree_removed": worktree_removed,
            "branch_deleted": branch_deleted,
            "retained_reason": retained_reason,
        }

    def cleanup(self, lane_id: str, *, expected_source_sha: str | None = None) -> dict[str, Any]:
        """Exact-SHA guarded worktree & branch cleanup executed strictly outside the task worktree."""
        lane = self.ledger.get_lane(lane_id)
        if lane is None:
            raise KeyError(f"Unknown lane: {lane_id}")
        self._collect_lane_tokens_best_effort(lane)
        teardown = self._teardown_lane_workspace_and_worktree(
            lane,
            expected_source_sha=expected_source_sha,
            strict=True,
            require_unmodified_head=False,
        )

        self.ledger.finish_open_agent_tasks(lane.lane_id, status="completed", outcome="cleaned")
        self.ledger.update_lane(
            lane.lane_id,
            status="CLEANED",
            blocker_summary=None,
            ceo_wake_pending=0,
            ceo_wake_retries=0,
        )
        self._resolve_lane_alerts(lane.lane_id, resolved_by="lane_cleaned")
        self.ledger.resolve_permission_requests(lane_id=lane.lane_id, outcome="unknown")
        self._drop_ceo_inbox_lane(lane.lane_id)
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        result = {
            "lane_id": lane.lane_id,
            "worktree_removed": teardown["worktree_removed"],
            "branch_deleted": teardown["branch_deleted"],
        }
        self.ledger.record_event("lane_cleaned", result, lane_id=lane.lane_id)
        return result

    def cancel_lane(
        self,
        target: str,
        *,
        reason: str = "cancelled_by_user",
        category: str = "cancelled",
    ) -> LaneRecord:
        """Cancel an active or blocked lane, closing its Herdr workspace and clean worktree/branch."""
        lane = self.find_lane(target) or self.ledger.get_lane(target)
        if lane is None:
            raise KeyError(f"Unknown lane: {target}")
        if lane.status in ("DONE", "CLEANED"):
            raise RuntimeError(f"Cannot cancel terminal lane {lane.lane_id} (status={lane.status})")
        self.ledger.finish_open_agent_tasks(lane.lane_id, status="cancelled", outcome=reason)
        self._collect_lane_tokens_best_effort(lane)
        teardown = self._teardown_lane_workspace_and_worktree(
            lane,
            strict=False,
            require_unmodified_head=True,
        )
        eff_cat = category or classify_failure_category(reason, stage=lane.stage, status="CANCELLED")
        updated = self.ledger.update_lane(
            lane.lane_id,
            status="CANCELLED",
            failure_category=eff_cat,
            blocker_summary=reason,
            completed_at=time.time(),
            ceo_wake_pending=0,
            ceo_wake_retries=0,
        )
        self.ledger.record_event(
            "lane_cancelled",
            {
                "lane_id": lane.lane_id,
                "reason": reason,
                "failure_category": eff_cat,
                "stage": lane.stage,
                **teardown,
            },
            lane_id=lane.lane_id,
        )
        self._resolve_lane_alerts(updated.lane_id, resolved_by="lane_cancelled")
        self.ledger.resolve_permission_requests(lane_id=updated.lane_id, outcome="cancelled")
        self._drop_ceo_inbox_lane(updated.lane_id)
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return updated

    def _close_held_lane_workspace(
        self,
        lane: LaneRecord,
        *,
        meta: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        """Close idle Herdr workspace/panes for a HELD lane while preserving its git worktree and sessions."""
        self._collect_lane_tokens_best_effort(lane)
        sessions = dict(meta.get("sessions")) if isinstance(meta.get("sessions"), dict) else {}
        if not self.dry_run:
            for role, pid in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane)):
                if pid and not sessions.get(role):
                    sid = self._pane_session_label(pid)
                    if sid:
                        sessions[role] = sid
        if sessions:
            meta = dict(meta)
            meta["sessions"] = sessions
        self.ledger.release_lock("wiki", lane.lane_id)
        workspace_closed = False
        if lane.workspace_id:
            try:
                self.herdr.workspace_close(lane.workspace_id)
                workspace_closed = True
            except Exception:
                workspace_closed = False
        return workspace_closed, meta

    def hold_lane(
        self,
        target: str,
        *,
        reason: str = "held_by_ceo",
        wait_on_lane: str | None = None,
        wait_on_alert: str | None = None,
        hold_hours: float | None = None,
        close_workspace: bool = True,
    ) -> LaneRecord:
        """Park a lane in HELD status, closing idle Herdr panes while preserving its worktree and session IDs."""
        lane = self.find_lane(target) or self.ledger.get_lane(target)
        if lane is None:
            raise KeyError(f"Unknown lane: {target}")
        if lane.status in ("DONE", "CLEANED", "CANCELLED"):
            raise RuntimeError(f"Cannot hold terminal lane {lane.lane_id} (status={lane.status})")
        now = time.time()
        meta = dict(lane.pipeline_meta or {})
        workspace_closed = False
        if close_workspace:
            workspace_closed, meta = self._close_held_lane_workspace(lane, meta=meta)
        hold_info: dict[str, Any] = {
            "reason": reason,
            "held_at": now,
            "prev_status": lane.status,
            "held_wake_key": lane.last_ceo_wake_key or "",
            "workspace_closed": workspace_closed,
            "keep_workspace": not close_workspace,
        }
        if wait_on_lane and str(wait_on_lane).strip():
            hold_info["wait_on_lane"] = str(wait_on_lane).strip()
        if wait_on_alert and str(wait_on_alert).strip():
            hold_info["wait_on_alert"] = str(wait_on_alert).strip()
        if hold_hours is not None and float(hold_hours) > 0:
            hold_info["hold_until"] = now + float(hold_hours) * 3600.0
        meta["hold"] = hold_info
        summary = f"Held: {reason}"
        if hold_info.get("wait_on_lane"):
            summary += f" (waiting on {hold_info['wait_on_lane']})"
        elif hold_info.get("wait_on_alert"):
            summary += f" (waiting on {hold_info['wait_on_alert']})"
        update_fields: dict[str, Any] = {
            "status": "HELD",
            "blocker_summary": summary[:200],
            "pipeline_meta": meta,
            "ceo_wake_pending": 0,
            "ceo_wake_retries": 0,
        }
        if workspace_closed:
            update_fields["workspace_id"] = None
            update_fields["orch_pane"] = None
            update_fields["brain_pane"] = None
            update_fields["build_pane"] = None
        updated = self.ledger.update_lane(lane.lane_id, **update_fields)
        self._drop_ceo_inbox_lane(updated.lane_id)
        self.ledger.record_event("lane_held", {"lane_id": updated.lane_id, **hold_info}, lane_id=updated.lane_id)
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return updated

    def unhold_lane(
        self,
        target: str,
        *,
        reason: str = "unheld",
        wake_ceo: bool = True,
    ) -> LaneRecord:
        """Release a HELD lane back to NEEDS_CEO (and optionally wake CEO immediately)."""
        lane = self.find_lane(target) or self.ledger.get_lane(target)
        if lane is None:
            raise KeyError(f"Unknown lane: {target}")
        if lane.status != "HELD":
            return lane
        meta = dict(lane.pipeline_meta or {})
        prev_hold = meta.pop("hold", None)
        updated = self.ledger.update_lane(
            lane.lane_id,
            status="NEEDS_CEO",
            blocker_summary=f"Unheld: {reason}"[:200],
            pipeline_meta=meta,
            last_ceo_wake_key=None,
            last_ceo_wake_at=None,
            ceo_wake_retries=0,
            ceo_wake_pending=0,
        )
        self._drop_ceo_inbox_lane(lane.lane_id)
        self.ledger.record_event(
            "lane_unheld",
            {"lane_id": updated.lane_id, "reason": reason, "prev_hold": prev_hold},
            lane_id=updated.lane_id,
        )
        if wake_ceo:
            if not self.dry_run and not getattr(self.herdr, "dry_run", False) and self._last_ceo_status is None:
                try:
                    _, _, ceo_status = self._collect_herdr_agent_state()
                    if ceo_status is not None:
                        self._last_ceo_status = ceo_status
                except Exception:
                    pass
            fdir = Path(updated.worktree_path) / FACTORY_DIR_NAME
            pkt: dict[str, Any] = {
                "event": "BLOCKED",
                "lane_id": updated.lane_id,
                "stage": updated.stage,
                "failure": f"unheld:{reason}",
                "blocker_path": str(fdir / "blocker.json"),
                "needs_human": False,
            }
            if not updated.workspace_id:
                pkt["workspace_closed"] = True
                pkt["resume_hint"] = f"Run factory-ctl resume {updated.lane_id} to reopen workspace and panes."
            blocker_inline = self._compact_blocker_inline(read_json(fdir / "blocker.json"))
            if blocker_inline:
                pkt["blocker"] = blocker_inline
            self._wake_ceo(updated, f"unheld:{updated.stage}:{int(time.time())}", pkt)
            updated = self.ledger.get_lane(updated.lane_id) or updated
        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return updated

    def _maybe_auto_unhold_lane(self, lane: LaneRecord) -> LaneRecord:
        if lane.status != "HELD":
            return lane
        meta = dict(lane.pipeline_meta) if isinstance(lane.pipeline_meta, dict) else {}
        hold_info = dict(meta.get("hold")) if isinstance(meta.get("hold"), dict) else {}
        now = time.time()
        trigger: str | None = None
        if hold_info:
            wait_lane_ref = str(hold_info.get("wait_on_lane") or "").strip()
            if wait_lane_ref:
                dep = self.ledger.get_lane(wait_lane_ref) or self.find_lane(wait_lane_ref)
                if dep is None:
                    for snap in self._fleet_snapshots:
                        if not snap.ok:
                            continue
                        for rlane in snap.lanes:
                            _, raw_id = split_machine_key(rlane.lane_id)
                            if wait_lane_ref in (rlane.lane_id, raw_id, rlane.issue_id):
                                dep = rlane
                                break
                        if dep is not None:
                            break
                if dep is not None and dep.status in ("DONE", "CLEANED", "CANCELLED"):
                    trigger = f"prereq_lane:{wait_lane_ref}:{dep.status}"
            if trigger is None:
                wait_alert_ref = str(hold_info.get("wait_on_alert") or "").strip()
                if wait_alert_ref:
                    all_alerts = self.ledger.list_alerts(open_only=False)
                    for al in all_alerts:
                        if al.alert_id == wait_alert_ref or al.dedupe_key == wait_alert_ref:
                            if al.status != "open":
                                trigger = f"alert_resolved:{wait_alert_ref}"
                            break
            if trigger is None:
                hold_until = hold_info.get("hold_until")
                if isinstance(hold_until, (int, float)) and hold_until > 0 and now >= float(hold_until):
                    trigger = "hold_expired"
        if trigger is not None:
            return self.unhold_lane(lane.lane_id, reason=trigger, wake_ceo=True)
        if lane.workspace_id and not hold_info.get("keep_workspace"):
            closed, next_meta = self._close_held_lane_workspace(lane, meta=meta)
            if closed:
                next_hold = dict(next_meta.get("hold")) if isinstance(next_meta.get("hold"), dict) else dict(hold_info)
                next_hold["workspace_closed"] = True
                next_meta["hold"] = next_hold
                updated = self.ledger.update_lane(
                    lane.lane_id,
                    workspace_id=None,
                    orch_pane=None,
                    brain_pane=None,
                    build_pane=None,
                    pipeline_meta=next_meta,
                )
                self.ledger.record_event(
                    "lane_held_workspace_closed",
                    {"lane_id": updated.lane_id, "previous_workspace_id": lane.workspace_id},
                    lane_id=updated.lane_id,
                )
                return updated
        return lane

    def _delivered_human_decision_ids(
        self,
        *,
        since_seconds: float = HUMAN_DECISION_RETRY_WINDOW_SECONDS,
    ) -> set[str]:
        since = time.time() - max(60.0, float(since_seconds))
        return {
            str(ev.payload.get("decision_id"))
            for ev in self.ledger.list_events(kind="human_decision_delivered", since=since)
            if isinstance(ev.payload, dict) and ev.payload.get("decision_id")
        }

    def _collect_undelivered_human_decisions(
        self,
        *,
        since_seconds: float = HUMAN_DECISION_RETRY_WINDOW_SECONDS,
    ) -> list[dict[str, Any]]:
        since = time.time() - max(60.0, float(since_seconds))
        delivered_ids = self._delivered_human_decision_ids(since_seconds=since_seconds)
        pending: list[dict[str, Any]] = []
        for ev in self.ledger.list_events(kind="human_decision", since=since):
            if not isinstance(ev.payload, dict):
                continue
            dec_id = str(ev.payload.get("decision_id") or "")
            if not dec_id or dec_id in delivered_ids:
                continue
            if not ev.payload.get("notify_ceo", True):
                continue
            packet = ev.payload.get("packet")
            if not isinstance(packet, dict):
                packet = {
                    "event": "HUMAN_DECISION",
                    "decision_id": dec_id,
                    "alert_id": ev.payload.get("alert_id") or "",
                    "lane_id": ev.payload.get("lane_id") or "",
                    "machine": ev.payload.get("machine") or "",
                    "title": ev.payload.get("title") or "",
                    "option": ev.payload.get("option") or "",
                    "decision": ev.payload.get("decision") or "",
                }
            target_agent = str(ev.payload.get("target_agent") or packet.get("target_agent") or "ceo").strip().lower()
            if target_agent not in ("ceo", "proactive"):
                target_agent = "ceo"
            pending.append(
                {
                    "decision_id": dec_id,
                    "lane_id": str(ev.payload.get("lane_id") or ""),
                    "machine": str(ev.payload.get("machine") or ""),
                    "target_agent": target_agent,
                    "packet": packet,
                    "created_at": float(ev.created_at or 0.0),
                }
            )
        return pending

    def _enqueue_pending_human_decisions(self) -> int:
        if self.fleet_config.is_worker():
            return 0
        added = 0
        proactive_cfg = self._explicit_proactive_config or load_proactive_config()
        for dec in self._collect_undelivered_human_decisions():
            dec_id = str(dec["decision_id"])
            key = f"decision:{dec_id}"
            target_agent = str(dec.get("target_agent") or "ceo")
            if target_agent == "proactive" and proactive_cfg.enabled:
                if key not in self._proactive_inbox:
                    msg = f"FACTORY_EVENT {json.dumps(dec['packet'], ensure_ascii=False, sort_keys=True)}"
                    self._enqueue_proactive_message(
                        key,
                        msg,
                        priority=-1,
                        decision_id=dec_id,
                        lane_id=str(dec.get("lane_id") or ""),
                        queued_at=dec["created_at"] or time.time(),
                    )
                    added += 1
            elif key not in self._ceo_inbox:
                self._ceo_inbox[key] = {
                    "key": key,
                    "lane_id": dec["lane_id"],
                    "machine": dec["machine"],
                    "wake_key": key,
                    "is_fleet": False,
                    "priority": -1,
                    "queued_at": dec["created_at"] or time.time(),
                    "packet": dec["packet"],
                }
                added += 1
        return added

    def _deployments_badge_summary(self) -> dict[str, int]:
        """Count active deployment statuses and active remediation lanes across local + fleet."""
        releases = list(self.ledger.list_releases(active_only=True))
        lanes = list(self.ledger.list_lanes(active_only=True))
        events = list(self.ledger.list_events(kind="release_remediation_spawned", limit=60))
        for snap in self._fleet_snapshots:
            if not snap.ok:
                continue
            releases.extend(r for r in snap.releases if not is_release_settled(r))
            lanes.extend(ln for ln in snap.lanes if is_lane_active(ln))
            events.extend(ev for ev in snap.recent_events if ev.kind == "release_remediation_spawned")
        failed = sum(1 for r in releases if r.status in RELEASE_FAILED_STATUSES)
        awaiting = sum(1 for r in releases if r.status == "await_deploy_approval")
        try:
            reminder_s = self.releases._get_releases_config().approval_reminder_seconds
        except Exception:
            reminder_s = 1800.0
        stalled_approvals = sum(
            1
            for r in releases
            if r.status == "await_deploy_approval"
            and is_release_approval_stalled(r, reminder_seconds=reminder_s)[0]
        )
        live = sum(
            1
            for r in releases
            if not is_release_settled(r)
            and r.status not in RELEASE_FAILED_STATUSES
            and r.status != "await_deploy_approval"
        )
        active_lane_ids = {ln.lane_id for ln in lanes if is_lane_active(ln)}
        active_raw_ids = {split_machine_key(lid)[1] for lid in active_lane_ids}
        remediating_lanes: set[str] = set()
        for ev in events:
            p = ev.payload if isinstance(ev.payload, dict) else {}
            lid = str(p.get("lane_id") or ev.lane_id or "").strip()
            if lid and (lid in active_lane_ids or split_machine_key(lid)[1] in active_raw_ids):
                remediating_lanes.add(split_machine_key(lid)[1] or lid)
        return {
            "failed": failed,
            "awaiting": awaiting,
            "stalled_approvals": stalled_approvals,
            "live": live,
            "remediating": len(remediating_lanes),
        }

    def _find_active_remediation_for_release(self, release_id: str) -> dict[str, Any] | None:
        _, raw_rid = split_machine_key(release_id)
        raw_rid = raw_rid or release_id
        lanes = list(self.ledger.list_lanes(active_only=True))
        for snap in self._fleet_snapshots:
            if snap.ok:
                lanes.extend(ln for ln in snap.lanes if is_lane_active(ln))
        active_by_id: dict[str, LaneRecord] = {}
        for ln in lanes:
            if not is_lane_active(ln):
                continue
            active_by_id[ln.lane_id] = ln
            _, raw_lid = split_machine_key(ln.lane_id)
            if raw_lid:
                active_by_id.setdefault(raw_lid, ln)
        events = list(self.ledger.list_events(kind="release_remediation_spawned", limit=80))
        for ev in reversed(events):
            p = ev.payload if isinstance(ev.payload, dict) else {}
            ev_rid = str(p.get("release_id") or "").strip()
            _, ev_raw_rid = split_machine_key(ev_rid)
            if raw_rid not in (ev_rid, ev_raw_rid):
                continue
            lid = str(p.get("lane_id") or ev.lane_id or "").strip()
            ln = active_by_id.get(lid) or active_by_id.get(split_machine_key(lid)[1])
            if ln is not None:
                return {
                    "lane_id": ln.lane_id,
                    "issue_id": str(p.get("issue_id") or ln.issue_id or ""),
                    "lane_status": ln.status,
                    "lane_stage": ln.stage,
                    "target_repo": str(p.get("target_repo") or ln.repo_root or ""),
                    "target_kind": str(p.get("target_kind") or ""),
                    "machine": ln.machine or str(p.get("machine") or ""),
                }
        return None

    def _has_prior_remediation_for_scope(self, scope_key: str) -> dict[str, Any] | None:
        if not scope_key:
            return None
        for ev in reversed(self.ledger.list_events(kind="release_remediation_spawned", limit=120)):
            p = ev.payload if isinstance(ev.payload, dict) else {}
            if str(p.get("scope_key") or "").strip() == scope_key:
                return dict(p)
        return None

    def remediate_release(
        self,
        release_target: str,
        *,
        target_mode: str = "auto",
        note: str = "",
        auto: bool = False,
        force: bool = False,
        focus: bool = False,
        create_bead_fn: Callable[..., Any] | None = None,
        worktree_base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Create a new persistent-fix bead and spawn a factory lane to investigate & fix a release failure."""
        raw_target = (release_target or "").strip()
        if not raw_target:
            raise ValueError("release_target is required")
        rem_m, resolved_rid, rel = self._resolve_release_decision_target(raw_target)
        if rel is None and not rem_m:
            rel = self.releases.find_release(raw_target)
            if rel is not None:
                resolved_rid = rel.release_id

        if rem_m and not self.dry_run:
            argv = [
                "release",
                "fix",
                resolved_rid or raw_target,
                "--target",
                (target_mode or "auto").strip() or "auto",
                "--json",
            ]
            if note.strip():
                argv.extend(["--note", note.strip()])
            if auto:
                argv.append("--auto")
            if force:
                argv.append("--force")
            if not focus:
                argv.append("--no-focus")
            res = run_remote_factory_json(rem_m, argv, timeout_s=60.0)
            if isinstance(res, dict):
                res.setdefault("machine", rem_m)
                if res.get("action") == "spawned":
                    self.ledger.record_event(
                        "release_remediation_spawned",
                        {
                            "release_id": qualify_machine_key(rem_m, resolved_rid or raw_target),
                            "raw_release_id": resolved_rid or raw_target,
                            "scope_key": res.get("scope_key") or "",
                            "fingerprint": res.get("fingerprint") or "",
                            "stage_idx": int(res.get("stage_idx") or 0),
                            "status": str(res.get("release_status") or ""),
                            "issue_id": str(res.get("issue_id") or ""),
                            "lane_id": qualify_machine_key(rem_m, str(res.get("lane_id") or "")) if res.get("lane_id") else "",
                            "target_repo": str(res.get("target_repo") or ""),
                            "target_repo_name": str(res.get("target_repo_name") or ""),
                            "target_kind": str(res.get("target_kind") or ""),
                            "rationale": str(res.get("rationale") or ""),
                            "auto": bool(auto),
                            "machine": rem_m,
                        },
                    )
                    self._publish_sidebar_stats()
                return res
            raise RuntimeError(f"Remote remediation on {rem_m} returned unexpected payload")

        if rel is None:
            raise ValueError(f"Release not found: {raw_target}")

        scope_key = release_remediation_scope_key(rel)
        lock_name = f"remediate:{scope_key}"
        lock_owner = f"pid:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        lock_acquired = False
        if not force:
            lock_acquired, lock_holder = self.ledger.acquire_lock(lock_name, lock_owner)
            if not lock_acquired:
                return {
                    "action": "already_in_progress",
                    "release_id": rel.release_id,
                    "scope_key": scope_key,
                    "holder": lock_holder,
                }

        try:
            if not force:
                existing_active = self._find_active_remediation_for_release(rel.release_id)
                if existing_active is not None:
                    return {
                        "action": "already_active",
                        "release_id": rel.release_id,
                        **existing_active,
                    }
                if auto:
                    prior = self._has_prior_remediation_for_scope(scope_key)
                    if prior is not None:
                        return {
                            "action": "already_remediated",
                            "release_id": rel.release_id,
                            "scope_key": scope_key,
                            "issue_id": prior.get("issue_id") or "",
                            "lane_id": prior.get("lane_id") or "",
                        }

            deploy_target = resolve_deploy_target(
                rel.repo_name,
                config_path=self.releases.config_path,
                kube_repo_override=self.releases.kube_repo_override,
            )
            log_tail = read_deploy_log_tail(rel.deploy_log_path, max_lines=40, max_chars=3500)
            target_kind, target_repo, rationale = classify_remediation_target(
                rel,
                kube_repo=deploy_target.kube_repo,
                log_tail=log_tail,
                target_mode=target_mode,
            )
            if not target_repo.is_dir():
                raise RuntimeError(f"Remediation target repo does not exist on this host: {target_repo}")
            if create_bead_fn is None and not has_onboarded_beads(target_repo):
                fallback_kind: str | None = None
                fallback_repo: Path | None = None
                fallback_note = ""
                if (
                    rel.status in ("deploy_failed", "rollout_failed")
                    and deploy_target.kube_repo.is_dir()
                    and has_onboarded_beads(deploy_target.kube_repo)
                ):
                    fallback_kind = "kube"
                    fallback_repo = deploy_target.kube_repo
                    fallback_note = f"Routed from beadless sub-repo {target_repo.name} to {deploy_target.kube_repo.name}."
                else:
                    home_resolved = Path.home().resolve()
                    try:
                        parents = list(target_repo.resolve().parents)[:2]
                    except OSError:
                        parents = []
                    for parent in parents:
                        if parent in (home_resolved, Path("/"), home_resolved.parent):
                            break
                        if parent.is_dir() and has_onboarded_beads(parent):
                            fallback_kind = target_kind
                            fallback_repo = parent
                            fallback_note = (
                                f"Routed from beadless sub-repo {target_repo} to umbrella Beads repo {parent.name}."
                            )
                            break
                if fallback_repo is not None and fallback_kind is not None:
                    target_kind = fallback_kind
                    target_repo = fallback_repo
                    rationale = f"{rationale} {fallback_note}".strip()
                else:
                    skip_payload = {
                        "action": "skipped_no_beads",
                        "release_id": rel.release_id,
                        "repo_name": rel.repo_name,
                        "scope_key": scope_key,
                        "status": rel.status,
                        "target_repo": str(target_repo),
                        "reason": "no_beads_database",
                        "auto": bool(auto),
                    }
                    self.ledger.record_event("release_remediation_skipped", skip_payload, lane_id=rel.lane_id)
                    self.ledger.open_alert(
                        f"Release remediation skipped (no Beads): {rel.repo_name}",
                        body=(
                            f"{rel.release_id} ({rel.status}) cannot auto-spawn a fix bead in {target_repo} "
                            "because the repository has no onboarded .beads database."
                        ),
                        lane_id=rel.lane_id,
                        issue_id=rel.issue_id,
                        repo=rel.repo_name,
                        source="release_remediation_skipped",
                        dedupe_key=f"release_remediation_no_beads:{scope_key}",
                    )
                    return skip_payload

            spec = build_release_remediation_bead(
                rel,
                target_kind=target_kind,
                target_repo=target_repo,
                kube_repo=deploy_target.kube_repo,
                rationale=rationale,
                log_tail=log_tail,
                operator_note=note,
                auto=auto,
            )
            creator = create_bead_fn or create_bead
            created = creator(
                target_repo,
                spec["title"],
                description=spec["description"],
                priority=spec["priority"],
                labels=spec["labels"],
            )
            issue_id = str(getattr(created, "id", "") or "").strip()
            if not issue_id:
                raise RuntimeError("create_bead did not return a valid bead ID")

            lane = self.spawn(
                target_repo,
                issue_id,
                title=spec["title"],
                body=spec["description"],
                worktree_base_dir=worktree_base_dir,
                focus=focus,
            )
            payload = {
                "action": "spawned",
                "release_id": rel.release_id,
                "raw_release_id": split_machine_key(rel.release_id)[1] or rel.release_id,
                "repo_name": rel.repo_name,
                "release_status": rel.status,
                "stage_idx": int(rel.current_stage_idx),
                "scope_key": spec["scope_key"],
                "fingerprint": spec["fingerprint"],
                "issue_id": issue_id,
                "lane_id": lane.lane_id,
                "workspace_id": lane.workspace_id,
                "target_repo": str(target_repo),
                "target_repo_name": target_repo.name,
                "target_kind": target_kind,
                "rationale": rationale,
                "auto": bool(auto),
                "machine": rel.machine or "",
            }
            self.ledger.record_event("release_remediation_spawned", payload, lane_id=lane.lane_id)
            try:
                self._publish_sidebar_stats()
            except Exception:
                pass
            if not self.dry_run:
                try:
                    self.herdr.notification_show(
                        f"Fix factory spawned: {rel.repo_name}",
                        body=f"{rel.status} → bead {issue_id} in {target_repo.name} ({lane.lane_id})",
                        sound="none",
                        level="info",
                        space_name="factory-deployments",
                    )
                except Exception:
                    pass
            return payload
        finally:
            if lock_acquired:
                try:
                    self.ledger.release_lock(lock_name, lock_owner)
                except Exception:
                    pass

    def _has_recent_remediation_failure_or_skip(
        self,
        scope_key: str,
        *,
        cooldown_s: float = 3600.0,
    ) -> bool:
        cutoff = time.time() - max(60.0, float(cooldown_s))
        for kind in ("release_remediation_skipped", "release_remediation_failed"):
            for ev in reversed(self.ledger.list_events(kind=kind, since=cutoff, limit=200)):
                p = ev.payload if isinstance(ev.payload, dict) else {}
                if str(p.get("scope_key") or "").strip() == scope_key:
                    return True
        return False

    def _maybe_auto_remediate_failed_releases(
        self,
        *,
        create_bead_fn: Callable[..., Any] | None = None,
        worktree_base_dir: Path | None = None,
        max_age_s: float = 86400.0,
    ) -> list[dict[str, Any]]:
        """Autonomously spawn bounded persistent-fix factory lanes for failing releases when enabled."""
        rel_cfg = self.releases._get_releases_config()
        if not rel_cfg.auto_remediate_failures:
            return []
        now = time.time()
        candidates = [
            r
            for r in self.ledger.list_releases(active_only=True)
            if r.status in RELEASE_FAILED_STATUSES
        ]
        if self.fleet_config.is_master():
            for snap in self._fleet_snapshots:
                if snap.ok and not snap.watch_running:
                    candidates.extend(r for r in snap.releases if r.status in RELEASE_FAILED_STATUSES)
        candidates.sort(key=lambda r: -(float(r.updated_at or r.created_at or 0.0)))
        results: list[dict[str, Any]] = []
        for rel in candidates:
            rel_ts = float(rel.updated_at or rel.created_at or 0.0)
            if max_age_s > 0 and rel_ts > 0 and (now - rel_ts) > max_age_s:
                continue
            eligible, _reason = is_release_auto_remediable(rel)
            if not eligible:
                continue
            is_local = not (rel.machine or "").strip()
            if is_local:
                if self.ledger.active_lane_count() >= self.max_lanes:
                    break
                if self.max_held_lanes is not None and self.ledger.held_lane_count() >= self.max_held_lanes:
                    break
            scope_key = release_remediation_scope_key(rel)
            if self._find_active_remediation_for_release(rel.release_id) is not None:
                continue
            if self._has_prior_remediation_for_scope(scope_key) is not None:
                continue
            if self._has_recent_remediation_failure_or_skip(scope_key):
                continue
            try:
                res = self.remediate_release(
                    rel.release_id,
                    target_mode="auto",
                    auto=True,
                    force=False,
                    focus=False,
                    create_bead_fn=create_bead_fn,
                    worktree_base_dir=worktree_base_dir,
                )
                results.append(res)
                if res.get("action") == "spawned":
                    break
            except Exception as exc:
                self.ledger.record_event(
                    "release_remediation_failed",
                    {
                        "release_id": rel.release_id,
                        "scope_key": scope_key,
                        "status": rel.status,
                        "error": str(exc)[:300],
                    },
                )
        return results

    def _pending_decisions_badge_count(self) -> int:
        """Count exactly the items the `factory-decisions` tab lists, without Jev gate calls."""
        from .hq_snapshot import build_pending_decisions

        alerts = list(self.ledger.list_alerts(open_only=True))
        lanes = [ln for ln in self.ledger.list_lanes(active_only=False) if ln.status not in ("CLEANED", "CANCELLED")]
        releases = [r for r in self.ledger.list_releases(active_only=True) if is_release_needs_operator_decision(r)]
        for snap in self._fleet_snapshots:
            if not snap.ok:
                continue
            alerts.extend(snap.open_alerts)
            lanes.extend(snap.lanes)
            releases.extend(r for r in snap.releases if is_release_needs_operator_decision(r))
        return len(build_pending_decisions(alerts=alerts, lanes=lanes, releases=releases))

    def list_pending_decisions(self, *, include_remote: bool = False) -> list[dict[str, Any]]:
        """List deduplicated canonical open alerts, NEEDS_USER/AWAIT_INTAKE lanes, and manual deploy approvals."""
        from .hq_snapshot import build_pending_decisions

        all_alerts = list(self.ledger.list_alerts(open_only=True))
        all_lanes = list(self.ledger.list_lanes(active_only=False))
        all_releases = list(self.ledger.list_releases(active_only=True))
        if include_remote and self.fleet_config.is_master() and not self.dry_run:
            try:
                snaps = self._fleet_snapshots or collect_fleet_snapshots(
                    self.fleet_config,
                    include_beads=False,
                    include_skills=False,
                    include_tokens=False,
                    max_cache_age_s=60.0,
                    hc_binary=self.herdr.hc_binary,
                )
                if not self._fleet_snapshots and snaps:
                    self._fleet_snapshots = list(snaps)
                for snap in snaps:
                    if snap.ok:
                        all_alerts.extend(snap.open_alerts)
                        all_lanes.extend(snap.lanes)
                        all_releases.extend(snap.releases)
            except Exception:
                pass

        sem_fn = None
        ready_fn = None
        if self.jev is not None and not self.dry_run:
            def _sem_dedupe(*, incoming: Mapping[str, Any], candidates: Mapping[str, Mapping[str, Any]], repo: str = "") -> Mapping[str, Any]:
                return self.jev.gate11_semantic_dedupe(incoming=incoming, candidates=candidates, repo=repo).decision

            def _dec_ready(**kwargs: Any) -> Mapping[str, Any]:
                return self.jev.gate12_decision_readiness(**kwargs).decision

            sem_fn = _sem_dedupe
            ready_fn = _dec_ready

        return build_pending_decisions(
            alerts=all_alerts,
            lanes=all_lanes,
            releases=all_releases,
            releases_cfg=self.releases._get_releases_config(),
            semantic_dedupe_fn=sem_fn,
            decision_readiness_fn=ready_fn,
        )

    def _resolve_release_decision_target(self, candidate_id: str) -> tuple[str, str, Any | None]:
        raw = (candidate_id or "").strip()
        if not raw:
            return ("", "", None)
        local_rel = self.ledger.get_release(raw)
        if local_rel is not None:
            return ("", local_rel.release_id, local_rel)
        rem_m, raw_rid = split_machine_key(raw)
        if rem_m and raw_rid:
            if not self._fleet_snapshots and self.fleet_config.is_master() and not self.dry_run:
                try:
                    snaps = collect_fleet_snapshots(
                        self.fleet_config,
                        include_beads=False,
                        include_skills=False,
                        include_tokens=False,
                        max_cache_age_s=300.0,
                        hc_binary=self.herdr.hc_binary,
                    )
                    if snaps:
                        self._fleet_snapshots = list(snaps)
                except Exception:
                    pass
            for snap in self._fleet_snapshots:
                if snap.ok and snap.machine == rem_m:
                    for rrel in snap.releases:
                        if rrel.release_id in (raw, raw_rid):
                            return (rem_m, raw_rid, rrel)
            if not raw_rid.startswith("alert-"):
                return (rem_m, raw_rid, None)
        return ("", "", None)

    def _find_recent_duplicate_decision(
        self,
        *,
        target_key: str,
        option: str,
        decision: str,
        window_s: float = 30.0,
    ) -> dict[str, Any] | None:
        if not target_key:
            return None
        cutoff = time.time() - max(1.0, float(window_s))
        for ev in reversed(self.ledger.list_events(since=cutoff, limit=30)):
            if ev.kind != "human_decision" or not isinstance(ev.payload, dict):
                continue
            p = ev.payload
            ev_targets = {
                str(p.get("release_id") or "").strip(),
                str(p.get("alert_id") or "").strip(),
                str(p.get("lane_id") or "").strip(),
            }
            ev_targets.discard("")
            if target_key not in ev_targets:
                continue
            ev_opt = str(p.get("option") or "").strip().upper()
            ev_dec = str(p.get("decision") or "").strip()
            if (option and ev_opt == option) or (decision and ev_dec == decision):
                return p
        return None

    def record_operator_decision(
        self,
        *,
        decision: str = "",
        alert_id: str | None = None,
        lane_id: str | None = None,
        release_id: str | None = None,
        option: str | None = None,
        ack_alert: bool = True,
        actor: str = "operator",
        notify_ceo: bool = True,
        target_agent: str | None = None,
    ) -> dict[str, Any]:
        """Persist an operator decision for an alert, lane, or manual release approval."""
        norm_alert_id = (alert_id or "").strip()
        norm_lane_id = (lane_id or "").strip()
        norm_release_id = (release_id or "").strip()
        norm_option = (option or "").strip().upper()
        norm_decision = (decision or "").strip()

        # Check if target resolves to a manual release approval (`await_deploy_approval` / `deploy_failed`).
        rel_machine = ""
        raw_rel_id = ""
        matched_rel = None
        for cand in (norm_release_id, norm_alert_id, norm_lane_id):
            if not cand:
                continue
            rm, rid, rrec = self._resolve_release_decision_target(cand)
            if rrec is not None or (cand == norm_release_id and rid):
                rel_machine, raw_rel_id, matched_rel = rm, rid, rrec
                break
        if matched_rel is not None or (norm_release_id and raw_rel_id):
            rel_full_id = matched_rel.release_id if matched_rel is not None else norm_release_id
            low_dec = norm_decision.lower()
            if norm_option == "1" or (not norm_option and low_dec.startswith(("deploy", "approve", "yes", "ship"))):
                action = "deploy"
            elif norm_option == "2" or (not norm_option and low_dec.startswith(("skip", "cancel", "no", "dismiss"))):
                action = "skip"
            else:
                raise ValueError("Release decision requires option 1 (deploy) or 2 (skip).")
            eff_opt = norm_option or ("1" if action == "deploy" else "2")
            dup_rel = self._find_recent_duplicate_decision(
                target_key=rel_full_id,
                option=eff_opt,
                decision=norm_decision,
            )
            if dup_rel is not None:
                return {
                    "decision_id": str(dup_rel.get("decision_id") or ""),
                    "alert_id": "",
                    "release_id": rel_full_id,
                    "lane_id": "",
                    "machine": rel_machine,
                    "target_agent": "deploy",
                    "title": str(dup_rel.get("title") or f"Release {rel_full_id}"),
                    "option": eff_opt,
                    "decision": str(dup_rel.get("decision") or ""),
                    "decision_path": "",
                    "alert_acked": True,
                    "delivery": "duplicate_suppressed",
                    "delivery_detail": f"already submitted {dup_rel.get('decision_id') or ''} for {rel_full_id}",
                }
            decision_id = f"dec-{uuid.uuid4().hex[:12]}"
            tag_label = (getattr(matched_rel, "tag", None) or raw_rel_id) if matched_rel is not None else raw_rel_id
            repo_name = getattr(matched_rel, "repo_name", "") if matched_rel is not None else ""
            title = f"Deploy {repo_name} {tag_label}".strip() if repo_name else f"Release {rel_full_id}"
            full_decision = (
                f"Option 1: Deploy {tag_label}" + (f" — {norm_decision}" if norm_decision else "")
                if action == "deploy"
                else f"Option 2: Skip {tag_label}" + (f" — {norm_decision}" if norm_decision else "")
            )
            if rel_machine:
                rem_args = ["release", action, raw_rel_id]
                if action == "skip":
                    rem_args.extend(["--reason", norm_decision or f"operator_decision:{decision_id}"])
                run_remote_factory_json(rel_machine, rem_args, hc_binary=self.herdr.hc_binary, timeout_s=30.0)
            else:
                watcher = ReleaseWatcher(self.ledger, herdr=self.herdr, dry_run=self.dry_run)
                if action == "deploy":
                    watcher.approve_deploy(raw_rel_id)
                else:
                    watcher.skip_release(raw_rel_id, reason=norm_decision or f"operator_decision:{decision_id}")
            via = f"release_{action}"
            self.ledger.record_event(
                "human_decision",
                {
                    "decision_id": decision_id,
                    "alert_id": "",
                    "release_id": rel_full_id,
                    "lane_id": "",
                    "machine": rel_machine,
                    "target_agent": "deploy",
                    "title": title,
                    "option": norm_option or ("1" if action == "deploy" else "2"),
                    "decision": full_decision,
                    "actor": actor,
                    "notify_ceo": False,
                },
            )
            self.ledger.record_event(
                "human_decision_delivered",
                {"decision_id": decision_id, "via": via, "target_agent": "deploy", "release_id": rel_full_id},
            )
            try:
                self._publish_sidebar_stats()
            except Exception:
                pass
            return {
                "decision_id": decision_id,
                "alert_id": "",
                "release_id": rel_full_id,
                "lane_id": "",
                "machine": rel_machine,
                "target_agent": "deploy",
                "title": title,
                "option": norm_option or ("1" if action == "deploy" else "2"),
                "decision": full_decision,
                "decision_path": "",
                "alert_acked": True,
                "delivery": via,
                "delivery_detail": f"executed release {action} for {rel_full_id}",
            }

        matched_alert = None
        open_alerts = self.ledger.list_alerts(open_only=True)
        remote_open_alerts: list[Any] = []
        if self.fleet_config.is_master():
            for snap in self._fleet_snapshots:
                if snap.ok:
                    remote_open_alerts.extend(snap.open_alerts)
        if norm_alert_id:
            matched_alert = next((a for a in open_alerts if a.alert_id == norm_alert_id), None)
            if matched_alert is None:
                matched_alert = next((a for a in remote_open_alerts if a.alert_id == norm_alert_id), None)
            if matched_alert is None:
                all_alerts = self.ledger.list_alerts(open_only=False)
                matched_alert = next((a for a in all_alerts if a.alert_id == norm_alert_id), None)
        elif norm_lane_id:
            _, raw_target_lid = split_machine_key(norm_lane_id)
            matched_alert = next(
                (a for a in open_alerts if a.lane_id in (norm_lane_id, raw_target_lid)),
                None,
            )
            if matched_alert is None:
                matched_alert = next(
                    (a for a in remote_open_alerts if a.lane_id in (norm_lane_id, raw_target_lid)),
                    None,
                )

        if matched_alert is not None:
            norm_alert_id = matched_alert.alert_id
            if not norm_lane_id and matched_alert.lane_id:
                norm_lane_id = matched_alert.lane_id

        machine = matched_alert.machine if (matched_alert and matched_alert.machine) else ""
        if norm_lane_id:
            rem_m, raw_lid = split_machine_key(norm_lane_id)
            if rem_m:
                machine = machine or rem_m
                norm_lane_id = raw_lid

        local_lane = (self.find_lane(norm_lane_id) or self.ledger.get_lane(norm_lane_id)) if (norm_lane_id and not machine) else None
        if local_lane is not None:
            norm_lane_id = local_lane.lane_id

        body_text = (matched_alert.body or "").replace("\\n", "\n") if matched_alert is not None else ""
        parsed_opts = dict(parse_decision_options(body_text))
        if norm_option and norm_option in parsed_opts:
            opt_text = f"Option {norm_option}: {parsed_opts[norm_option]}"
            full_decision = f"{opt_text} — {norm_decision}" if norm_decision else opt_text
        elif norm_option:
            full_decision = f"Option {norm_option}: {norm_decision}" if norm_decision else f"Option {norm_option}"
        else:
            full_decision = norm_decision

        if not full_decision:
            raise ValueError("Decision text or --option is required.")

        dup_target = norm_alert_id or norm_lane_id
        dup_prev = self._find_recent_duplicate_decision(
            target_key=dup_target,
            option=norm_option,
            decision=full_decision,
        )
        if dup_prev is not None:
            return {
                "decision_id": str(dup_prev.get("decision_id") or ""),
                "alert_id": norm_alert_id,
                "lane_id": norm_lane_id,
                "machine": machine,
                "target_agent": str(dup_prev.get("target_agent") or "ceo"),
                "title": str(dup_prev.get("title") or ""),
                "option": norm_option,
                "decision": str(dup_prev.get("decision") or full_decision),
                "decision_path": "",
                "alert_acked": True,
                "delivery": "duplicate_suppressed",
                "delivery_detail": f"already submitted {dup_prev.get('decision_id') or ''} for {dup_target}",
            }

        decision_id = f"dec-{uuid.uuid4().hex[:12]}"
        decided_at = time.time()
        title = matched_alert.title if matched_alert is not None else (
            f"Decision for {norm_lane_id}" if norm_lane_id else "Operator decision"
        )
        decision_path = ""
        if local_lane is not None:
            wt = Path(local_lane.worktree_path)
            if wt.exists():
                fdir = factory_dir(wt)
                dec_file = fdir / "operator_decision.json"
                write_json(
                    dec_file,
                    {
                        "decision_id": decision_id,
                        "alert_id": norm_alert_id,
                        "lane_id": local_lane.lane_id,
                        "option": norm_option,
                        "decision": full_decision,
                        "actor": actor,
                        "decided_at": decided_at,
                    },
                )
                decision_path = str(dec_file)

        explicit_target = (target_agent or "").strip().lower()
        if explicit_target in ("ceo", "proactive"):
            resolved_target = explicit_target
        else:
            resolved_target = decision_target_agent(
                matched_alert.source if matched_alert is not None else "",
                norm_lane_id,
            )

        packet: dict[str, Any] = {
            "event": "HUMAN_DECISION",
            "decision_id": decision_id,
            "alert_id": norm_alert_id,
            "lane_id": norm_lane_id,
            "target_agent": resolved_target,
            "title": title,
            "option": norm_option,
            "decision": full_decision,
            "actor": actor,
        }
        if machine:
            packet["machine"] = machine
        if matched_alert is not None:
            if matched_alert.issue_id:
                packet["issue_id"] = matched_alert.issue_id
            if matched_alert.repo:
                packet["repo"] = matched_alert.repo
        elif local_lane is not None:
            packet["issue_id"] = local_lane.issue_id
            packet["repo"] = local_lane.repo_name
        if decision_path:
            packet["decision_path"] = decision_path

        self.ledger.record_event(
            "human_decision",
            {
                "decision_id": decision_id,
                "alert_id": norm_alert_id,
                "lane_id": norm_lane_id,
                "machine": machine,
                "target_agent": resolved_target,
                "title": title,
                "option": norm_option,
                "decision": full_decision,
                "actor": actor,
                "notify_ceo": notify_ceo,
                "packet": packet,
            },
            lane_id=local_lane.lane_id if local_lane is not None else (norm_lane_id or None),
        )

        matched_issue_id = (
            ((matched_alert.issue_id or "").strip() if matched_alert is not None else "")
            or (local_lane.issue_id if local_lane is not None else "")
        )
        alert_acked = False
        if ack_alert and norm_alert_id:
            rem_alert_machine, raw_alert_id = split_machine_key(norm_alert_id)
            if rem_alert_machine and raw_alert_id and not self.dry_run:
                try:
                    run_remote_factory_json(
                        rem_alert_machine,
                        ["alert", "ack", "--id", raw_alert_id],
                        hc_binary=self.herdr.hc_binary,
                        timeout_s=15.0,
                    )
                    alert_acked = True
                except Exception:
                    pass
            count = self.ledger.resolve_alerts(alert_id=norm_alert_id, resolved_by="operator_decision")
            if count > 0:
                alert_acked = True
            if matched_issue_id:
                sib_count = self.ledger.resolve_alerts(issue_id=matched_issue_id, resolved_by="operator_decision")
                if sib_count > 0:
                    alert_acked = True
                self.ledger.resolve_proactive_proposals(issue_id=matched_issue_id, status="dismissed")
                if self.fleet_config.is_master() and not self.dry_run:
                    remote_machines_with_issue = {
                        a.machine
                        for a in remote_open_alerts
                        if a.machine and (a.issue_id or "").strip() == matched_issue_id
                    }
                    for rmach in sorted(remote_machines_with_issue):
                        try:
                            run_remote_factory_json(
                                rmach,
                                ["alert", "ack", "--issue", matched_issue_id],
                                hc_binary=self.herdr.hc_binary,
                                timeout_s=15.0,
                            )
                            alert_acked = True
                        except Exception:
                            pass
            if matched_alert and matched_alert.dedupe_key:
                self.ledger.resolve_alerts(dedupe_key=matched_alert.dedupe_key, resolved_by="operator_decision")
                self.ledger.resolve_proactive_proposals(dedupe_key=matched_alert.dedupe_key, status="dismissed")

        if not self.dry_run and is_operator_skip_decision(norm_option, full_decision):
            try:
                kw_cfg = self._explicit_kube_watch_config or load_kube_watch_config()
                matched_repo_name = (
                    ((matched_alert.repo or "").strip() if matched_alert is not None else "")
                    or (local_lane.repo_name if local_lane is not None else "")
                )
                record_kube_watch_operator_skip(
                    self.ledger,
                    issue_id=matched_issue_id,
                    title=matched_alert.title if matched_alert is not None else title,
                    decision_id=decision_id,
                    decided_at=decided_at,
                    decision_text=full_decision,
                    repo_name=matched_repo_name,
                    cfg=kw_cfg,
                )
            except Exception:
                pass

        if hasattr(self.ledger, "find_dispatch_item_by_lane"):
            try:
                disp_item = None
                if local_lane is not None:
                    disp_item = self.ledger.find_dispatch_item_by_lane(local_lane.lane_id)
                elif norm_lane_id:
                    disp_item = self.ledger.find_dispatch_item_by_lane(norm_lane_id)
                if disp_item is None and matched_issue_id:
                    disp_item = self.ledger.find_dispatch_item_by_issue(matched_issue_id)
                if disp_item is None and not matched_issue_id and norm_lane_id:
                    disp_item = self.ledger.find_dispatch_item_by_issue(norm_lane_id)
                if disp_item is not None and disp_item.status == "paused_human_decision":
                    self.ledger.update_dispatch_item(
                        disp_item.item_key,
                        meta_update={
                            "human_decision_approved": True,
                            "human_decision_id": decision_id,
                            "human_decision_at": time.time(),
                        },
                    )
            except Exception:
                pass

        delivery = "not_requested"
        delivery_detail = ""
        if notify_ceo:
            target_live_status: str | None = None
            target_agent_kind: str | None = None
            target_found = False
            if not self.dry_run:
                try:
                    for ag in self.herdr.agent_list():
                        if isinstance(ag, dict) and str(ag.get("name") or "").strip().lower() == resolved_target:
                            target_found = True
                            target_live_status = str(ag.get("agent_status") or ag.get("status") or "").strip().lower() or None
                            target_agent_kind = str(
                                ag.get("agent_kind") or ag.get("kind") or ag.get("agent_type") or ag.get("agent") or ""
                            ).strip().lower() or None
                            break
                except Exception:
                    target_live_status = None
            bg_task_override = False
            if not self.dry_run and target_live_status == "working":
                bg_task_override = self._is_singleton_idle_despite_working(
                    resolved_target,
                    agent_kind=target_agent_kind,
                )
            if not self.dry_run and (
                target_live_status == "blocked"
                or (target_live_status == "working" and not bg_task_override)
            ):
                delivery = "queued_for_watch"
                delivery_detail = f"{resolved_target} is {target_live_status}; factory-watch will deliver automatically when idle"
            else:
                text = json.dumps(packet, ensure_ascii=False, sort_keys=True)
                prompt_target = resolved_target
                try:
                    if prompt_target == "ceo":
                        self._prepare_ceo_prompt(source="operator_decision")
                    else:
                        self._record_singleton_prompt(prompt_target)
                    res = self.herdr.agent_prompt(prompt_target, f"FACTORY_EVENT {text}", wait=False)
                    if _prompt_result_not_started(res):
                        delivery = "queued_for_watch"
                        delivery_detail = f"{prompt_target} did not accept prompt; queued for factory-watch"
                    else:
                        ev_payload: dict[str, Any] = {
                            "decision_id": decision_id,
                            "via": "direct" if prompt_target == "ceo" else "direct:proactive",
                            "target_agent": prompt_target,
                        }
                        if bg_task_override:
                            ev_payload["bg_task_override"] = True
                        self.ledger.record_event(
                            "human_decision_delivered",
                            ev_payload,
                            lane_id=local_lane.lane_id if local_lane is not None else (norm_lane_id or None),
                        )
                        delivery = f"sent_to_{prompt_target}"
                        delivery_detail = f"delivered directly to {prompt_target.upper()}"
                except Exception as exc:
                    if prompt_target == "proactive" and not target_found:
                        try:
                            self._prepare_ceo_prompt(source="operator_decision_fallback")
                            res_fb = self.herdr.agent_prompt("ceo", f"FACTORY_EVENT {text}", wait=False)
                            if _prompt_result_not_started(res_fb):
                                delivery = "queued_for_watch"
                                delivery_detail = "proactive unavailable; ceo did not accept prompt; queued for factory-watch"
                            else:
                                self.ledger.record_event(
                                    "human_decision_delivered",
                                    {"decision_id": decision_id, "via": "direct:ceo_fallback", "target_agent": "ceo"},
                                    lane_id=local_lane.lane_id if local_lane is not None else (norm_lane_id or None),
                                )
                                delivery = "sent_to_ceo"
                                delivery_detail = "proactive unavailable; delivered directly to CEO"
                        except Exception as exc2:
                            delivery = "queued_for_watch"
                            delivery_detail = f"queued for factory-watch ({exc2})"
                    else:
                        delivery = "queued_for_watch"
                        delivery_detail = f"queued for factory-watch ({exc})"

        try:
            self._publish_sidebar_stats()
        except Exception:
            pass
        return {
            "decision_id": decision_id,
            "alert_id": norm_alert_id,
            "lane_id": norm_lane_id,
            "machine": machine,
            "target_agent": resolved_target,
            "title": title,
            "option": norm_option,
            "decision": full_decision,
            "decision_path": decision_path,
            "alert_acked": alert_acked,
            "delivery": delivery,
            "delivery_detail": delivery_detail,
        }

    @staticmethod
    def _clamp_board_line(line: str, width: int | None) -> str:
        if width is None:
            return line
        max_w = max(1, width)
        if len(line) <= max_w:
            return line
        if max_w <= 3:
            return line[:max_w]
        return line[: max_w - 3] + "..."

    def render_board(
        self,
        *,
        width: int | None = None,
        max_rows: int | None = None,
        tz: tzinfo | None = None,
        sort_by: str = "urgency",
        filter_mode: str = "all",
        offset: int = 0,
        agent_statuses: Mapping[str, str] | None = None,
        live_agents: Sequence[Mapping[str, Any]] | None = None,
        agent_summary: Mapping[str, Any] | None = None,
    ) -> str:
        now = time.time()
        remote_lanes: list[LaneRecord] = []
        remote_tokens: list[TokenUsageRecord] = []
        progress_map: dict[str, ProgressSnapshot] = {}
        merged_statuses: dict[str, str] = dict(agent_statuses or {})
        for snap in self._fleet_snapshots:
            if snap.ok:
                remote_lanes.extend(snap.lanes)
                remote_tokens.extend(snap.token_usage)
                progress_map.update(snap.progress)
                merged_statuses.update(snap.agent_statuses)
        local_lanes = self.ledger.list_lanes(active_only=False)
        for ln in local_lanes:
            if is_lane_active(ln):
                try:
                    prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
                except Exception:
                    prog = None
                if prog is not None:
                    progress_map[ln.lane_id] = prog
        local_active = sum(1 for ln in local_lanes if is_lane_slot_active(ln))
        all_lanes = [*local_lanes, *remote_lanes]
        summary = summarize_lane_statuses(
            all_lanes,
            progress=progress_map,
            agent_statuses=merged_statuses,
            now=now,
        )
        lanes = filter_and_sort_lanes(
            all_lanes,
            filter_mode=filter_mode,
            sort_by=sort_by,
            progress=progress_map,
            agent_statuses=merged_statuses,
            now=now,
        )
        active_count = summary["active"]
        held_count = summary["held"]
        wiki_lock = self.ledger.lock_status("wiki")
        kpis_line = render_compact_kpis(
            compute_stats(
                self.ledger,
                include_jev=False,
                extra_lanes=remote_lanes or None,
                extra_token_usage=remote_tokens or None,
            )
        )
        display_max_lanes = resolve_fleet_max_lanes(
            self.max_lanes,
            self._fleet_snapshots,
            is_master=self.fleet_config.is_master(),
            local_active_lanes=local_active,
        )
        held_suffix = f", {held_count} held" if held_count else ""
        header_title = f"=== WORKDAY AGENT FACTORY ({active_count}/{display_max_lanes} active{held_suffix}) ==="
        honcho_label = (
            "ok"
            if (has_honcho_plugin() and has_honcho_api_key())
            else ("MISSING PLUGIN" if not has_honcho_plugin() else "MISSING KEY")
        )
        held_stat = f" ⏸{held_count}" if held_count else ""
        lock_line = (
            f"▲{summary['attention']} ⏱{summary['waiting']}{held_stat} ●{summary['working']} ○{summary['idle']} ✓{summary['ready']} | "
            f"Wiki: {wiki_lock['holder'] if wiki_lock else 'free'} | "
            f"Honcho: {honcho_label} | "
            f"Jev: {', '.join(k for k, v in self.jev.active_gates.items() if v) or 'none'}"
        )

        fleet_line: str | None = None
        if self._fleet_snapshots:
            fleet_bits: list[str] = []
            for snap in self._fleet_snapshots:
                s = snap.summary_dict()
                hld_bit = f"/⏸{s['held_lanes']}" if s.get("held_lanes") else ""
                if not s["ok"]:
                    fleet_bits.append(f"{snap.machine}({s['state']})")
                elif s["open_alerts"] > 0 or s["blocked_lanes"] > 0:
                    fleet_bits.append(f"▲{snap.machine}:{s['active_lanes']}L{hld_bit}/{s['open_alerts'] + s['blocked_lanes']}!")
                else:
                    fleet_bits.append(f"●{snap.machine}:{s['active_lanes']}L{hld_bit}")
            fleet_line = "Fleet: " + " · ".join(fleet_bits)

        lane_col_w = 24 if remote_lanes else 18
        if width is None or width >= 105:
            col_header = f"{'LANE':<{lane_col_w}} {'STAGE':<9} {'STATUS':<14} {'PANES':<5} {'MODEL':<14} {'REP':<3} {'CREATED':<16} {'ELAPSED':<7} BLOCKER"
            div_w = 126 + (lane_col_w - 18)
            divider = "-" * (div_w if width is None else min(width, div_w))
        elif width >= 72:
            col_header = f"{'LANE':<16} {'STAGE':<9} {'STATUS':<14} {'REP':<3} {'CREATED':<11} {'ELAPSED':<7} BLOCKER"
            divider = "-" * width
        else:
            col_header = f"{'LANE':<16} {'STAGE':<9} {'STATUS':<14} {'REP':<3} ELAPSED"
            divider = "-" * max(1, width)

        agents_line: str | None = None
        eff_agent_summary = agent_summary
        if eff_agent_summary is None and live_agents is not None:
            eff_agent_summary = summarize_fleet_agents(live_agents)
        if eff_agent_summary is not None and int(eff_agent_summary.get("online") or 0) > 0:
            agents_line = format_agent_summary_line(eff_agent_summary)
            if live_agents and int(eff_agent_summary.get("working") or 0) > 0:
                working_labels: list[str] = []
                for ag in live_agents:
                    if str(ag.get("status") or "").strip().lower() != "working":
                        continue
                    label = str(ag.get("name") or ag.get("address") or "").strip()
                    mach = str(ag.get("machine") or "local").strip()
                    if label:
                        working_labels.append(f"{label}@{mach}" if mach != "local" else label)
                    if len(working_labels) >= 6:
                        break
                if working_labels:
                    agents_line += " [" + ", ".join(working_labels) + "]"

        lines = [
            self._clamp_board_line(header_title, width),
            self._clamp_board_line(lock_line, width),
            self._clamp_board_line(kpis_line, width),
        ]
        if fleet_line is not None:
            lines.append(self._clamp_board_line(fleet_line, width))
        if agents_line is not None:
            lines.append(self._clamp_board_line(agents_line, width))
        lines.extend(
            [
                "",
                self._clamp_board_line(col_header, width),
                self._clamp_board_line(divider, width),
            ]
        )

        start = max(0, int(offset))
        visible_lanes = lanes[start : start + max_rows] if (max_rows is not None and max_rows > 0) else lanes[start:]
        glyph_map = {"working": "●", "idle": "○", "blocked": "!", "done": "✓"}
        for ln in visible_lanes:
            elapsed_s = int((ln.completed_at or now) - ln.created_at)
            mins, secs = divmod(max(0, elapsed_s), 60)
            elapsed_str = f"{mins:02d}m{secs:02d}s"
            prog = progress_map.get(ln.lane_id)
            meta = describe_lane_status(ln, progress=prog, agent_statuses=merged_statuses, now=now)
            status_text = f"{meta.icon} {meta.label}"
            blocker = (ln.blocker_summary or "").replace("\r", " ").replace("\n", " ")
            if width is None or width >= 105:
                created_str = format_epoch_timestamp(ln.created_at, tz=tz, compact=False)[:16]
                panes = lane_pane_statuses(ln, merged_statuses)
                pane_str = "".join(glyph_map.get(st, "?") for _r, st in panes) if panes else f"{ln.lane_count}p"
                prefix = (
                    f"{ln.lane_id[:lane_col_w]:<{lane_col_w}} {ln.stage[:9]:<9} {status_text[:14]:<14} {pane_str[:5]:<5} "
                    f"{ln.builder_model[:14]:<14} {ln.repair_rounds:<3} {created_str:<16} {elapsed_str[:7]:<7} "
                )
                rem = 32 if width is None else max(8, width - len(prefix))
                if not blocker and prog is not None:
                    blocker = prog.compact_summary(rem, now=now)
                row = prefix + blocker[:rem]
            elif width >= 72:
                created_str = format_epoch_timestamp(ln.created_at, tz=tz, compact=True)[:11]
                prefix = (
                    f"{ln.lane_id[:16]:<16} {ln.stage[:9]:<9} {status_text[:14]:<14} "
                    f"{ln.repair_rounds:<3} {created_str:<11} {elapsed_str[:7]:<7} "
                )
                rem = max(8, width - len(prefix))
                if not blocker and prog is not None:
                    blocker = prog.compact_summary(rem, now=now)
                row = prefix + blocker[:rem]
            else:
                row = (
                    f"{ln.lane_id[:16]:<16} {ln.stage[:9]:<9} {status_text[:14]:<14} "
                    f"{ln.repair_rounds:<3} {elapsed_str}"
                )
            lines.append(self._clamp_board_line(row, width))

        if not lanes:
            empty_msg = "(no lanes yet — run: factory-ctl spawn <repo> <issue-id>)" if not all_lanes else f"(no lanes match filter={filter_mode})"
            lines.append(self._clamp_board_line(empty_msg, width))
        elif len(lanes) > start + len(visible_lanes) or start > 0:
            remaining = max(0, len(lanes) - (start + len(visible_lanes)))
            more_msg = f"... +{remaining} more (offset {start}/{len(lanes)})" if start > 0 else f"... +{remaining} more"
            lines.append(self._clamp_board_line(more_msg, width))

        active_rel_by_id: dict[str, ReleaseRecord] = {}
        for rel in self.ledger.list_releases(active_only=True):
            if not is_release_settled(rel):
                active_rel_by_id[rel.release_id] = rel
        for snap in self._fleet_snapshots:
            if not snap.ok:
                continue
            for rel in snap.releases:
                if not is_release_settled(rel) and rel.release_id not in active_rel_by_id:
                    active_rel_by_id[rel.release_id] = rel
        if active_rel_by_id:
            try:
                rel_cfg = self.releases._get_releases_config()
            except Exception:
                rel_cfg = None

            def _rel_urgency(r: ReleaseRecord) -> tuple[int, float]:
                if r.status in RELEASE_FAILED_STATUSES:
                    bucket = 0
                elif r.status == "await_deploy_approval":
                    bucket = 1
                else:
                    bucket = 2
                return (bucket, -(r.updated_at or r.created_at or 0.0))

            sorted_rels = sorted(active_rel_by_id.values(), key=_rel_urgency)
            failed_n = sum(1 for r in sorted_rels if r.status in RELEASE_FAILED_STATUSES)
            awaiting_n = sum(1 for r in sorted_rels if r.status == "await_deploy_approval")
            live_n = len(sorted_rels) - failed_n - awaiting_n
            bucket_parts: list[str] = []
            if failed_n:
                bucket_parts.append(f"▲{failed_n} failed")
            if awaiting_n:
                bucket_parts.append(f"◌{awaiting_n} awaiting")
            if live_n:
                bucket_parts.append(f"●{live_n} live")
            summary_header = (
                f"Releases in flight: {len(sorted_rels)} ({' · '.join(bucket_parts)}) — factory-ctl deployments --up"
            )
            lines.append("")
            lines.append(self._clamp_board_line(summary_header, width))
            max_rel_rows = 6
            for rel in sorted_rels[:max_rel_rows]:
                if rel.status in RELEASE_FAILED_STATUSES:
                    glyph = "▲"
                elif rel.status == "await_deploy_approval":
                    glyph = "◌"
                else:
                    glyph = "●"
                tag_or_sha = rel.tag or rel.commit_sha[:8]
                st = rel.current_stage
                stage_str = (
                    f"{st.get('name', '?')}({rel.current_stage_idx + 1}/{len(rel.stages)})"
                    if st and rel.stages
                    else "-"
                )
                detail_bits: list[str] = []
                if rel.status == "await_deploy_approval" and st is not None:
                    if bool(st.get("hold")):
                        detail_bits.append("stage_on_hold")
                    if rel_cfg is not None:
                        _elig, auto_reason = should_auto_deploy_stage(rel, st, rel_cfg)
                        if auto_reason and auto_reason not in detail_bits:
                            detail_bits.append(auto_reason)
                raw_detail = (rel.error_summary or rel.rollout_detail or "").replace("\r", " ").replace("\n", " ").strip()
                if raw_detail:
                    detail_bits.append(raw_detail)
                detail_str = " | ".join(detail_bits)
                row_text = (
                    f"  {glyph} {rel.release_id}  {rel.repo_name} {tag_or_sha}  {rel.status}  {stage_str}"
                )
                if detail_str:
                    row_text = f"{row_text}  {detail_str}"
                lines.append(self._clamp_board_line(row_text, width))
            if len(sorted_rels) > max_rel_rows:
                rem_rels = len(sorted_rels) - max_rel_rows
                lines.append(
                    self._clamp_board_line(
                        f"... +{rem_rels} more releases (run: factory-ctl release list --active-only)",
                        width,
                    )
                )
        return "\n".join(lines)
