"""SQLite state store, global wiki lock, and pi-team-run wrapper for factory-ctl."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import sqlite3
import statistics
import subprocess
import time
import urllib.parse
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory"
DEFAULT_DB_PATH = DEFAULT_STATE_DIR / "state.db"
PI_TEAM_RUN = Path.home() / ".pi/agent/bin/pi-team-run"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lanes (
    lane_id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    repo_name TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    delivery_mode TEXT NOT NULL,
    delivery_style TEXT NOT NULL,
    lane_count INTEGER NOT NULL,
    builder_model TEXT NOT NULL,
    workspace_id TEXT,
    orch_pane TEXT,
    brain_pane TEXT,
    build_pane TEXT,
    pi_run_id TEXT,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    repair_rounds INTEGER NOT NULL DEFAULT 0,
    finding_counts_json TEXT NOT NULL DEFAULT '{}',
    ceo_wakes INTEGER NOT NULL DEFAULT 0,
    human_escalations INTEGER NOT NULL DEFAULT 0,
    jev_overrides INTEGER NOT NULL DEFAULT 0,
    first_pass_accept INTEGER,
    last_candidate_sha TEXT,
    last_ceo_wake_key TEXT,
    last_ceo_wake_at REAL,
    ceo_wake_retries INTEGER NOT NULL DEFAULT 0,
    ceo_wake_pending INTEGER NOT NULL DEFAULT 0,
    blocker_summary TEXT,
    pipeline_version TEXT,
    pipeline_meta_json TEXT NOT NULL DEFAULT '{}',
    failure_category TEXT,
    experiment_json TEXT NOT NULL DEFAULT '{}',
    prompt_variant TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE TABLE IF NOT EXISTS locks (
    name TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    acquired_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id TEXT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at, id);

CREATE TABLE IF NOT EXISTS agent_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id TEXT NOT NULL,
    role TEXT NOT NULL,
    stage TEXT NOT NULL,
    action TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    model TEXT NOT NULL,
    pane_id TEXT,
    status TEXT NOT NULL,
    outcome TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS token_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL,
    runtime TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    api_calls INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    source TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    UNIQUE(lane_id, scope, runtime, role, model, session_id)
);

CREATE TABLE IF NOT EXISTS pipeline_changes (
    version TEXT PRIMARY KEY,
    parent_version TEXT,
    factory_git_sha TEXT,
    prompts_hash TEXT NOT NULL,
    gates_hash TEXT NOT NULL,
    experiments_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS advisor_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    since_spec TEXT NOT NULL,
    repo_filter TEXT,
    pipeline_version TEXT,
    jev_decision_json TEXT NOT NULL DEFAULT '{}',
    llm_model TEXT,
    llm_session_id TEXT,
    status TEXT NOT NULL,
    digest TEXT NOT NULL,
    recommendations_json TEXT NOT NULL DEFAULT '[]',
    filed_beads_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS releases (
    release_id TEXT PRIMARY KEY,
    lane_id TEXT,
    issue_id TEXT,
    repo_root TEXT NOT NULL,
    repo_name TEXT NOT NULL,
    repo_slug TEXT,
    base_branch TEXT NOT NULL DEFAULT 'main',
    commit_sha TEXT NOT NULL,
    pr_number INTEGER,
    pr_url TEXT,
    tag TEXT,
    status TEXT NOT NULL,
    ci_state TEXT NOT NULL DEFAULT 'pending',
    ci_checks_json TEXT NOT NULL DEFAULT '{}',
    failed_checks_json TEXT NOT NULL DEFAULT '[]',
    risk_flags_json TEXT NOT NULL DEFAULT '[]',
    stages_json TEXT NOT NULL DEFAULT '[]',
    current_stage_idx INTEGER NOT NULL DEFAULT 0,
    deploy_mode TEXT NOT NULL DEFAULT 'none',
    deploy_pid INTEGER,
    deploy_boot_id TEXT,
    deploy_log_path TEXT,
    kube_pr_number INTEGER,
    kube_pr_url TEXT,
    kube_merge_sha TEXT,
    previous_pins_json TEXT NOT NULL DEFAULT '{}',
    rollback_cmd TEXT,
    rollout_detail TEXT,
    verifying_rollout_started_at REAL,
    last_notified_key TEXT,
    error_summary TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE TABLE IF NOT EXISTS skill_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_hash TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    attempt_id TEXT NOT NULL,
    retry_round INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    runtime TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    session_hash TEXT NOT NULL,
    parent_session_hash TEXT NOT NULL DEFAULT '',
    skill_id TEXT NOT NULL,
    skill_revision TEXT NOT NULL DEFAULT '',
    skill_tier TEXT NOT NULL DEFAULT '',
    evidence_kind TEXT NOT NULL,
    measurement_status TEXT NOT NULL DEFAULT 'observed',
    read_count INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'unknown',
    elapsed_ms INTEGER,
    tool_calls INTEGER,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    recorded_at REAL NOT NULL,
    UNIQUE(attempt_id, session_hash, skill_id, skill_revision, evidence_kind)
);

CREATE TABLE IF NOT EXISTS skill_attempt_totals (
    attempt_id TEXT PRIMARY KEY,
    task_hash TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    retry_round INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    runtime TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    measurement_status TEXT NOT NULL DEFAULT 'observed',
    outcome TEXT NOT NULL DEFAULT 'unknown',
    elapsed_ms INTEGER,
    tool_calls INTEGER,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    recorded_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_evaluations (
    eval_id TEXT PRIMARY KEY,
    tier INTEGER NOT NULL,
    source TEXT NOT NULL,
    skill_id TEXT NOT NULL,
    skill_revision TEXT NOT NULL DEFAULT '',
    peer_skill_id TEXT NOT NULL DEFAULT '',
    peer_skill_revision TEXT NOT NULL DEFAULT '',
    runtime TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    blocked_reason TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    sample_size INTEGER NOT NULL DEFAULT 0,
    pass_delta_pp REAL,
    median_elapsed_delta_ms REAL,
    median_token_delta REAL,
    disagreement_count INTEGER NOT NULL DEFAULT 0,
    expected_loads INTEGER NOT NULL DEFAULT 0,
    missed_loads INTEGER NOT NULL DEFAULT 0,
    unexpected_loads INTEGER NOT NULL DEFAULT 0,
    explicit_loads INTEGER NOT NULL DEFAULT 0,
    deterministic_pass INTEGER,
    rubric_verdict TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    recorded_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    lane_id TEXT,
    source TEXT NOT NULL DEFAULT 'notify',
    title TEXT NOT NULL,
    body TEXT,
    sound TEXT,
    issue_id TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL,
    resolved_by TEXT
);

CREATE TABLE IF NOT EXISTS llm_provider_health (
    provider_key TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    open_until REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    last_ok_at REAL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kube_watch_items (
    fingerprint TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    cluster TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'warning',
    bead_id TEXT NOT NULL DEFAULT '',
    pr_number INTEGER,
    head_sha TEXT NOT NULL DEFAULT '',
    triage_action TEXT NOT NULL DEFAULT 'propose',
    status TEXT NOT NULL DEFAULT 'open',
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    resolved_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS agy_watch_items (
    fingerprint TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    host TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    bead_id TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    resolved_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS agy_startup_errors (
    error_id TEXT PRIMARY KEY,
    machine TEXT NOT NULL DEFAULT '',
    agy_version TEXT NOT NULL DEFAULT '',
    lane_id TEXT,
    issue_id TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    pane_id TEXT NOT NULL DEFAULT '',
    error_kind TEXT NOT NULL,
    expected_model TEXT NOT NULL DEFAULT '',
    propagated_model_label TEXT NOT NULL DEFAULT '',
    model_flag_failed INTEGER NOT NULL DEFAULT 0,
    model_resolution_errors INTEGER NOT NULL DEFAULT 0,
    network_timeouts INTEGER NOT NULL DEFAULT 0,
    ccpa_fallback INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 1,
    err_sig TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    resolved_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS jev_watch_items (
    fingerprint TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    model_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    bead_id TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    resolved_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS thinker_watch_items (
    item_key TEXT PRIMARY KEY,
    item_type TEXT NOT NULL DEFAULT 'thought',
    thought_id TEXT NOT NULL DEFAULT '',
    action_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    entry_kind TEXT NOT NULL DEFAULT '',
    work_mode TEXT NOT NULL DEFAULT '',
    stage2_model_tier TEXT NOT NULL DEFAULT '',
    outcome_status TEXT NOT NULL DEFAULT '',
    resolved_repo TEXT NOT NULL DEFAULT '',
    matched_candidate_key TEXT NOT NULL DEFAULT '',
    bead_id TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    completed_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS proactive_triage (
    dedupe_key TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    bead_updated_at TEXT NOT NULL DEFAULT '',
    triaged_at REAL NOT NULL,
    snooze_until REAL NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS proactive_proposals (
    dedupe_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'bead',
    issue_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2,
    repo TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '',
    recommended_model TEXT NOT NULL DEFAULT 'Gemini Helium (Low)',
    tier_reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    delivered INTEGER NOT NULL DEFAULT 0,
    fallback_target TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    alert_id TEXT NOT NULL DEFAULT '',
    lane_id TEXT NOT NULL DEFAULT '',
    proposed_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS wiki_queue (
    receipt_id TEXT PRIMARY KEY,
    lane_id TEXT NOT NULL DEFAULT '',
    source_machine TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    error_kind TEXT NOT NULL DEFAULT '',
    next_retry_at REAL,
    applied_sha TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    applied_at REAL
);

CREATE TABLE IF NOT EXISTS permission_requests (
    request_id TEXT PRIMARY KEY,
    machine TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    space_name TEXT NOT NULL DEFAULT '',
    lane_id TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    pane_id TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT '',
    prompt_kind TEXT NOT NULL DEFAULT 'permission',
    tool_kind TEXT NOT NULL DEFAULT 'unknown',
    requested_action TEXT NOT NULL DEFAULT '',
    normalized_pattern TEXT NOT NULL DEFAULT '',
    suggested_rule TEXT NOT NULL DEFAULT '',
    bypass_sandbox INTEGER NOT NULL DEFAULT 0,
    excerpt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    outcome TEXT NOT NULL DEFAULT 'open',
    requested_at REAL NOT NULL,
    resolved_at REAL,
    wait_seconds REAL
);

CREATE TABLE IF NOT EXISTS portfolio_sync_runs (
    run_id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    completed_at REAL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    collector_verdict TEXT NOT NULL DEFAULT '',
    gate_action TEXT NOT NULL DEFAULT '',
    gate_active INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    bead_id TEXT NOT NULL DEFAULT '',
    pr_url TEXT NOT NULL DEFAULT '',
    digest_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS dispatch_pipelines (
    pipeline_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'bead',
    status TEXT NOT NULL DEFAULT 'pending',
    epic_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS dispatch_items (
    item_key TEXT PRIMARY KEY,
    pipeline_id TEXT NOT NULL DEFAULT '',
    stage_name TEXT NOT NULL DEFAULT '',
    stage_order INTEGER NOT NULL DEFAULT 0,
    issue_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    repo_path TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    labels_json TEXT NOT NULL DEFAULT '[]',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'bead',
    action_id TEXT NOT NULL DEFAULT '',
    lane_id TEXT NOT NULL DEFAULT '',
    release_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 2,
    human_decision_gate INTEGER NOT NULL DEFAULT 0,
    deploy_mode TEXT NOT NULL DEFAULT '',
    base_ref TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    git_freshness_json TEXT NOT NULL DEFAULT '{}',
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at REAL NOT NULL DEFAULT 0.0,
    attempts INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_attempt_at REAL NOT NULL DEFAULT 0.0,
    circuit_open_until REAL NOT NULL DEFAULT 0.0,
    pause_reason TEXT NOT NULL DEFAULT '',
    paused_at REAL,
    last_error TEXT NOT NULL DEFAULT '',
    dead_letter_reason TEXT NOT NULL DEFAULT '',
    dead_lettered_at REAL,
    completed_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_lane_created ON events (lane_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_events_kind_created ON events (kind, created_at, id);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_lane ON agent_tasks (lane_id, started_at, id);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks (status, started_at);
CREATE INDEX IF NOT EXISTS idx_token_usage_lane ON token_usage (lane_id, scope);
CREATE INDEX IF NOT EXISTS idx_token_usage_scope ON token_usage (scope, recorded_at);
CREATE INDEX IF NOT EXISTS idx_releases_status ON releases (status, updated_at);
CREATE INDEX IF NOT EXISTS idx_releases_repo_commit ON releases (repo_name, commit_sha);
CREATE INDEX IF NOT EXISTS idx_skill_obs_skill ON skill_observations (skill_id, skill_revision, recorded_at);
CREATE INDEX IF NOT EXISTS idx_skill_obs_source ON skill_observations (source, recorded_at);
CREATE INDEX IF NOT EXISTS idx_skill_obs_task ON skill_observations (task_hash, attempt_id);
CREATE INDEX IF NOT EXISTS idx_skill_totals_source ON skill_attempt_totals (source, recorded_at);
CREATE INDEX IF NOT EXISTS idx_skill_eval_skill ON skill_evaluations (skill_id, skill_revision, tier, recorded_at);
CREATE INDEX IF NOT EXISTS idx_alerts_status_created ON alerts (status, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_lane_status ON alerts (lane_id, status);
CREATE INDEX IF NOT EXISTS idx_kube_watch_status ON kube_watch_items (status, source_type, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_kube_watch_bead ON kube_watch_items (bead_id);
CREATE INDEX IF NOT EXISTS idx_agy_watch_status ON agy_watch_items (status, source_type, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_agy_watch_host ON agy_watch_items (host, source_type);
CREATE INDEX IF NOT EXISTS idx_agy_startup_errors_created ON agy_startup_errors (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agy_startup_errors_kind_ver ON agy_startup_errors (error_kind, agy_version, created_at);
CREATE INDEX IF NOT EXISTS idx_agy_startup_errors_lane ON agy_startup_errors (lane_id, created_at);
CREATE INDEX IF NOT EXISTS idx_jev_watch_status ON jev_watch_items (status, source_type, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_thinker_watch_items_status ON thinker_watch_items(status, item_type, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_wiki_queue_status ON wiki_queue (status, created_at);
CREATE INDEX IF NOT EXISTS idx_wiki_queue_lane ON wiki_queue (lane_id);
CREATE INDEX IF NOT EXISTS idx_proactive_proposals_status ON proactive_proposals (status, proposed_at);
CREATE INDEX IF NOT EXISTS idx_proactive_proposals_issue ON proactive_proposals (issue_id, status);
CREATE INDEX IF NOT EXISTS idx_perm_req_status ON permission_requests (status, requested_at);
CREATE INDEX IF NOT EXISTS idx_perm_req_pane ON permission_requests (pane_id, status);
CREATE INDEX IF NOT EXISTS idx_perm_req_pattern ON permission_requests (role, repo_name, normalized_pattern);
CREATE INDEX IF NOT EXISTS idx_portfolio_sync_runs_started ON portfolio_sync_runs (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_dispatch_pipelines_status ON dispatch_pipelines (status, updated_at);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_status ON dispatch_items (status, next_attempt_at, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_pipeline ON dispatch_items (pipeline_id, stage_order, created_at);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_issue ON dispatch_items (issue_id, repo);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_lane ON dispatch_items (lane_id);
CREATE INDEX IF NOT EXISTS idx_dispatch_items_lease ON dispatch_items (status, lease_expires_at);

CREATE TABLE IF NOT EXISTS niche_promotions (
    idempotency_key TEXT PRIMARY KEY,
    cluster_id INTEGER,
    repo TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL DEFAULT '',
    issue_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_niche_promotions_issue ON niche_promotions (repo, issue_id);
"""

_LANE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("pipeline_version", "TEXT"),
    ("pipeline_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("failure_category", "TEXT"),
    ("experiment_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("prompt_variant", "TEXT"),
    ("last_ceo_wake_at", "REAL"),
    ("ceo_wake_retries", "INTEGER NOT NULL DEFAULT 0"),
    ("ceo_wake_pending", "INTEGER NOT NULL DEFAULT 0"),
)

_ALERT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("issue_id", "TEXT NOT NULL DEFAULT ''"),
    ("repo", "TEXT NOT NULL DEFAULT ''"),
    ("repo_path", "TEXT NOT NULL DEFAULT ''"),
    ("machine", "TEXT NOT NULL DEFAULT ''"),
    ("dedupe_key", "TEXT NOT NULL DEFAULT ''"),
)

_WIKI_QUEUE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("error_kind", "TEXT NOT NULL DEFAULT ''"),
    ("next_retry_at", "REAL"),
)

_RELEASE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("deploy_boot_id", "TEXT"),
    ("verifying_rollout_started_at", "REAL"),
)

_DISPATCH_PIPELINE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("repo", "TEXT NOT NULL DEFAULT ''"),
    ("repo_path", "TEXT NOT NULL DEFAULT ''"),
    ("source", "TEXT NOT NULL DEFAULT 'bead'"),
    ("status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("epic_id", "TEXT NOT NULL DEFAULT ''"),
    ("completed_at", "REAL"),
    ("meta_json", "TEXT NOT NULL DEFAULT '{}'"),
)

_DISPATCH_ITEM_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("pipeline_id", "TEXT NOT NULL DEFAULT ''"),
    ("stage_name", "TEXT NOT NULL DEFAULT ''"),
    ("stage_order", "INTEGER NOT NULL DEFAULT 0"),
    ("repo_path", "TEXT NOT NULL DEFAULT ''"),
    ("machine", "TEXT NOT NULL DEFAULT ''"),
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("body", "TEXT NOT NULL DEFAULT ''"),
    ("labels_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("source", "TEXT NOT NULL DEFAULT 'bead'"),
    ("action_id", "TEXT NOT NULL DEFAULT ''"),
    ("lane_id", "TEXT NOT NULL DEFAULT ''"),
    ("release_id", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("priority", "INTEGER NOT NULL DEFAULT 2"),
    ("human_decision_gate", "INTEGER NOT NULL DEFAULT 0"),
    ("deploy_mode", "TEXT NOT NULL DEFAULT ''"),
    ("base_ref", "TEXT NOT NULL DEFAULT ''"),
    ("base_sha", "TEXT NOT NULL DEFAULT ''"),
    ("git_freshness_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("lease_owner", "TEXT NOT NULL DEFAULT ''"),
    ("lease_expires_at", "REAL NOT NULL DEFAULT 0.0"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
    ("next_attempt_at", "REAL NOT NULL DEFAULT 0.0"),
    ("circuit_open_until", "REAL NOT NULL DEFAULT 0.0"),
    ("pause_reason", "TEXT NOT NULL DEFAULT ''"),
    ("paused_at", "REAL"),
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("dead_letter_reason", "TEXT NOT NULL DEFAULT ''"),
    ("dead_lettered_at", "REAL"),
    ("completed_at", "REAL"),
    ("meta_json", "TEXT NOT NULL DEFAULT '{}'"),
)

_TRANSIENT_WIKI_ERROR_MARKERS: tuple[str, ...] = (
    "timed out",
    "timeoutexpired",
    "connection reset",
    "connection refused",
    "connection closed",
    "kex_exchange_identification",
    "non-fast-forward",
    "[rejected]",
    "fetch first",
    "remote unpack failed",
    "could not read from remote repository",
    "git fetch failed",
    "git push failed",
    "git ls-remote",
    "git worktree",
    "git execution error",
    "wiki_dir missing",
    "reclaimed stale processing lock",
    "broken pipe",
    "network is unreachable",
    "temporary failure in name resolution",
    "ssh: connect",
    "ssh: could not resolve",
)


def classify_wiki_error_kind(error: str) -> str:
    low = (error or "").strip().lower()
    if not low:
        return ""
    if any(marker in low for marker in _TRANSIENT_WIKI_ERROR_MARKERS):
        return "transient"
    return "validation"

_ALERT_BEAD_LINE_RE = re.compile(r"(?m)^(?:Beads?|Issue):\s*(.+)$")
_ALERT_PIPE_REPO_RE = re.compile(r"\|\s*Repo:\s*([A-Za-z0-9_.-]+)")
_ALERT_IN_REPO_RE = re.compile(r"\bin\s+([A-Za-z0-9_.-]+)\s*$")
_ALERT_PAREN_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+\s*\(([^)]+)\)")
_ALERT_PROPOSAL_TITLE_RE = re.compile(r"^Proposal:\s*([A-Za-z0-9_.-]+)\b")


def extract_alert_bead_refs(body: str | None, *, title: str | None = None) -> tuple[list[str], str]:
    """Extract referenced bead issue IDs and repo name from an alert body/title."""
    bead_ids: list[str] = []
    repo = ""
    if body:
        match = _ALERT_BEAD_LINE_RE.search(body)
        if match:
            line = match.group(1).strip()
            pipe_repo = _ALERT_PIPE_REPO_RE.search(line)
            if pipe_repo:
                repo = pipe_repo.group(1).strip()
                head = line[: pipe_repo.start()].strip()
            else:
                line_before_pipe = line.split("|", 1)[0].strip()
                head = re.split(r"\.(?:\s|$)", line_before_pipe, maxsplit=1)[0].strip()
                in_repo = _ALERT_IN_REPO_RE.search(head)
                if in_repo:
                    repo = in_repo.group(1).strip()
                    head = head[: in_repo.start()].strip()
                else:
                    paren = _ALERT_PAREN_REPO_RE.match(head)
                    if paren:
                        for seg in paren.group(1).split(","):
                            cand_repo = seg.strip()
                            if (
                                cand_repo
                                and " " not in cand_repo
                                and ":" not in cand_repo
                                and not re.fullmatch(r"P[0-4]", cand_repo)
                            ):
                                repo = cand_repo
                                break
            without_parens = re.sub(r"\([^)]*\)", "", head)
            for part in without_parens.split(","):
                tok = part.strip().rstrip(".:;")
                if tok and re.fullmatch(r"[A-Za-z0-9_.-]+", tok) and tok not in bead_ids:
                    bead_ids.append(tok)
    if not bead_ids and title:
        tmatch = _ALERT_PROPOSAL_TITLE_RE.match(title.strip())
        if tmatch:
            bead_ids.append(tmatch.group(1).strip())
    return (bead_ids, repo)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


SKILL_SOURCES = frozenset({"live", "eval", "fixture"})
SKILL_RUNTIMES = frozenset({"agy", "opencode_go"})
SKILL_ROLES = frozenset({"ceo", "orch", "brain", "build", "subagent", "cold_audit", "eval"})
SKILL_TIERS = frozenset({"", "workspace", "global", "plugin", "builtin"})
SKILL_EVIDENCE_KINDS = frozenset(
    {"advertised", "requested", "loaded", "denied_read", "failed_read", "unobserved"}
)
SKILL_MEASUREMENT_STATUSES = frozenset({"observed", "unobserved"})
SKILL_OUTCOMES = frozenset({"pass", "fail", "unknown"})
SKILL_EVAL_STATUSES = frozenset({"ok", "blocked", "incomplete", "fail"})

_UNSAFE_SKILL_TEXT_RE = re.compile(
    r"(?:/home/|/Users/|/tmp/|/var/|/etc/|~/|[A-Za-z]:\\|"
    r"Bearer\s+|sk-[A-Za-z0-9_-]{8,}|OPENCODE_GO_API_KEY|"
    r"\b(?:api_key|password|secret|token)\s*=)",
    re.IGNORECASE,
)

_ENUM_ALLOWLISTS: dict[str, frozenset[str]] = {
    "source": SKILL_SOURCES,
    "runtime": SKILL_RUNTIMES,
    "role": SKILL_ROLES,
    "skill_tier": SKILL_TIERS,
    "evidence_kind": SKILL_EVIDENCE_KINDS,
    "measurement_status": SKILL_MEASUREMENT_STATUSES,
    "outcome": SKILL_OUTCOMES,
    "status": SKILL_EVAL_STATUSES,
}


def sanitize_skill_field(field_name: str, value: Any) -> str:
    """Validate and sanitize a skill metadata string against the privacy allowlist."""
    text = "" if value is None else str(value).strip()
    if field_name in _ENUM_ALLOWLISTS:
        allowed = _ENUM_ALLOWLISTS[field_name]
        if text not in allowed:
            raise ValueError(f"Unsupported {field_name}: {text!r}")
        return text
    if "\n" in text or "\r" in text or "\0" in text:
        raise ValueError(f"Control characters disallowed in {field_name}")
    if len(text) > 160:
        raise ValueError(f"Field {field_name} exceeds 160 characters")
    if text and _UNSAFE_SKILL_TEXT_RE.search(text):
        raise ValueError(f"Disallowed path or credential pattern in {field_name}")
    if field_name != "model" and ("/" in text or "\\" in text):
        raise ValueError(f"Path separator disallowed in {field_name}")
    if field_name == "model" and text.count("/") > 1:
        raise ValueError(f"Disallowed path in model: {text!r}")
    return text


def sanitize_skill_metrics(metrics: Mapping[str, Any] | None) -> dict[str, Any]:
    """Allowlist numeric, boolean, and short identifier metric entries only."""
    if not metrics:
        return {}
    clean: dict[str, Any] = {}
    for raw_k, raw_v in metrics.items():
        key = sanitize_skill_field("metric_key", raw_k)
        if isinstance(raw_v, bool) or raw_v is None:
            clean[key] = raw_v
        elif isinstance(raw_v, (int, float)):
            clean[key] = raw_v
        elif isinstance(raw_v, str):
            clean[key] = sanitize_skill_field("metric_val", raw_v)
        elif isinstance(raw_v, (list, tuple)):
            clean[key] = [
                v if isinstance(v, (int, float, bool)) else sanitize_skill_field("metric_item", v)
                for v in raw_v[:16]
            ]
        else:
            raise ValueError(f"Unsupported metric value type for {key}")
    return clean


@dataclass
class LaneRecord:
    lane_id: str
    issue_id: str
    repo_root: str
    repo_name: str
    worktree_path: str
    branch: str
    base_branch: str
    base_sha: str
    delivery_mode: str
    delivery_style: str
    lane_count: int
    builder_model: str
    workspace_id: str | None
    orch_pane: str | None
    brain_pane: str | None
    build_pane: str | None
    pi_run_id: str | None
    stage: str
    status: str
    repair_rounds: int
    finding_counts: dict[str, int]
    ceo_wakes: int
    human_escalations: int
    jev_overrides: int
    first_pass_accept: int | None
    last_candidate_sha: str | None
    last_ceo_wake_key: str | None
    blocker_summary: str | None
    created_at: float
    updated_at: float
    completed_at: float | None
    pipeline_version: str | None = None
    pipeline_meta: dict[str, Any] = field(default_factory=dict)
    failure_category: str | None = None
    experiments: dict[str, str] = field(default_factory=dict)
    prompt_variant: str | None = None
    last_ceo_wake_at: float | None = None
    ceo_wake_retries: int = 0
    ceo_wake_pending: int = 0
    machine: str = ""

    @property
    def initial_builder_model(self) -> str:
        raw = str((self.pipeline_meta or {}).get("initial_builder_model") or "").strip()
        return raw or self.builder_model

    def to_dict(self) -> dict[str, Any]:
        out = {
            "lane_id": self.lane_id,
            "issue_id": self.issue_id,
            "repo_root": self.repo_root,
            "repo_name": self.repo_name,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "base_sha": self.base_sha,
            "delivery_mode": self.delivery_mode,
            "delivery_style": self.delivery_style,
            "lane_count": self.lane_count,
            "builder_model": self.builder_model,
            "workspace_id": self.workspace_id,
            "orch_pane": self.orch_pane,
            "brain_pane": self.brain_pane,
            "build_pane": self.build_pane,
            "pi_run_id": self.pi_run_id,
            "stage": self.stage,
            "status": self.status,
            "repair_rounds": self.repair_rounds,
            "finding_counts": self.finding_counts,
            "ceo_wakes": self.ceo_wakes,
            "human_escalations": self.human_escalations,
            "jev_overrides": self.jev_overrides,
            "first_pass_accept": self.first_pass_accept,
            "last_candidate_sha": self.last_candidate_sha,
            "last_ceo_wake_key": self.last_ceo_wake_key,
            "last_ceo_wake_at": self.last_ceo_wake_at,
            "ceo_wake_retries": self.ceo_wake_retries,
            "ceo_wake_pending": self.ceo_wake_pending,
            "blocker_summary": self.blocker_summary,
            "pipeline_version": self.pipeline_version,
            "pipeline_meta": self.pipeline_meta,
            "failure_category": self.failure_category,
            "experiments": self.experiments,
            "prompt_variant": self.prompt_variant,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }
        if self.machine:
            out["machine"] = self.machine
        return out


@dataclass(frozen=True)
class ProviderHealthRecord:
    provider_key: str
    consecutive_failures: int
    open_until: float
    last_error: str
    last_ok_at: float | None
    updated_at: float

    def is_open(self, *, now: float | None = None) -> bool:
        ref = time.time() if now is None else float(now)
        return self.open_until > ref

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_key": self.provider_key,
            "consecutive_failures": self.consecutive_failures,
            "open_until": self.open_until,
            "last_error": self.last_error,
            "last_ok_at": self.last_ok_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class KubeWatchItem:
    fingerprint: str
    source_type: str
    cluster: str
    repo_name: str
    repo_root: str
    title: str
    severity: str
    bead_id: str
    pr_number: int | None
    head_sha: str
    triage_action: str
    status: str
    first_seen_at: float
    last_seen_at: float
    resolved_at: float | None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "source_type": self.source_type,
            "cluster": self.cluster,
            "repo_name": self.repo_name,
            "repo_root": self.repo_root,
            "title": self.title,
            "severity": self.severity,
            "bead_id": self.bead_id,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "triage_action": self.triage_action,
            "status": self.status,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "resolved_at": self.resolved_at,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class AgyWatchItem:
    fingerprint: str
    source_type: str
    host: str
    version: str
    status: str
    bead_id: str
    repo_root: str
    title: str
    summary: str
    first_seen_at: float
    last_seen_at: float
    resolved_at: float | None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "source_type": self.source_type,
            "host": self.host,
            "version": self.version,
            "status": self.status,
            "bead_id": self.bead_id,
            "repo_root": self.repo_root,
            "title": self.title,
            "summary": self.summary,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "resolved_at": self.resolved_at,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class ThinkerWatchItem:
    item_key: str
    item_type: str
    thought_id: str
    action_id: str
    stage: str
    status: str
    entry_kind: str
    work_mode: str
    stage2_model_tier: str
    outcome_status: str
    resolved_repo: str
    matched_candidate_key: str
    bead_id: str
    last_error: str
    attempts: int
    first_seen_at: float
    last_seen_at: float
    completed_at: float | None = None
    meta_json: str = "{}"

    def to_dict(self) -> dict[str, Any]:
        try:
            meta = json.loads(self.meta_json or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return {
            "item_key": self.item_key,
            "item_type": self.item_type,
            "thought_id": self.thought_id,
            "action_id": self.action_id,
            "stage": self.stage,
            "status": self.status,
            "entry_kind": self.entry_kind,
            "work_mode": self.work_mode,
            "stage2_model_tier": self.stage2_model_tier,
            "outcome_status": self.outcome_status,
            "resolved_repo": self.resolved_repo,
            "matched_candidate_key": self.matched_candidate_key,
            "bead_id": self.bead_id,
            "last_error": self.last_error,
            "attempts": self.attempts,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "completed_at": self.completed_at,
            "meta": meta,
        }


@dataclass(frozen=True)
class WikiQueueRecord:
    receipt_id: str
    lane_id: str
    source_machine: str
    repo_name: str
    commit_sha: str
    title: str
    payload: dict[str, Any]
    status: str
    attempts: int
    last_error: str
    applied_sha: str
    created_at: float
    updated_at: float
    applied_at: float | None = None
    error_kind: str = ""
    next_retry_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "lane_id": self.lane_id,
            "source_machine": self.source_machine,
            "repo_name": self.repo_name,
            "commit_sha": self.commit_sha,
            "title": self.title,
            "payload": self.payload,
            "status": self.status,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "error_kind": self.error_kind,
            "next_retry_at": self.next_retry_at,
            "applied_sha": self.applied_sha,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "applied_at": self.applied_at,
        }


@dataclass(frozen=True)
class PortfolioSyncRun:
    run_id: str
    started_at: float
    completed_at: float | None
    dry_run: bool
    collector_verdict: str
    gate_action: str
    gate_active: bool
    outcome: str
    bead_id: str
    pr_url: str
    digest_path: str
    error: str
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "dry_run": self.dry_run,
            "collector_verdict": self.collector_verdict,
            "gate_action": self.gate_action,
            "gate_active": self.gate_active,
            "outcome": self.outcome,
            "bead_id": self.bead_id,
            "pr_url": self.pr_url,
            "digest_path": self.digest_path,
            "error": self.error,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class DispatchPipelineRecord:
    pipeline_id: str
    title: str
    repo: str
    repo_path: str
    source: str
    status: str
    epic_id: str
    created_at: float
    updated_at: float
    completed_at: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pipeline_id": self.pipeline_id,
            "title": self.title,
            "repo": self.repo,
            "repo_path": self.repo_path,
            "source": self.source,
            "status": self.status,
            "epic_id": self.epic_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class DispatchItemRecord:
    item_key: str
    pipeline_id: str
    stage_name: str
    stage_order: int
    issue_id: str
    repo: str
    repo_path: str
    machine: str
    title: str
    body: str
    labels: tuple[str, ...]
    depends_on: tuple[str, ...]
    source: str
    action_id: str
    lane_id: str
    release_id: str
    status: str
    priority: int
    human_decision_gate: bool
    deploy_mode: str
    base_ref: str
    base_sha: str
    git_freshness: dict[str, Any]
    lease_owner: str
    lease_expires_at: float
    attempts: int
    consecutive_failures: int
    max_attempts: int
    next_attempt_at: float
    circuit_open_until: float
    pause_reason: str
    paused_at: float | None
    last_error: str
    dead_letter_reason: str
    dead_lettered_at: float | None
    completed_at: float | None
    created_at: float
    updated_at: float
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_key": self.item_key,
            "pipeline_id": self.pipeline_id,
            "stage_name": self.stage_name,
            "stage_order": self.stage_order,
            "issue_id": self.issue_id,
            "repo": self.repo,
            "repo_path": self.repo_path,
            "machine": self.machine,
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "depends_on": list(self.depends_on),
            "source": self.source,
            "action_id": self.action_id,
            "lane_id": self.lane_id,
            "release_id": self.release_id,
            "status": self.status,
            "priority": self.priority,
            "human_decision_gate": self.human_decision_gate,
            "deploy_mode": self.deploy_mode,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "git_freshness": self.git_freshness,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "attempts": self.attempts,
            "consecutive_failures": self.consecutive_failures,
            "max_attempts": self.max_attempts,
            "next_attempt_at": self.next_attempt_at,
            "circuit_open_until": self.circuit_open_until,
            "pause_reason": self.pause_reason,
            "paused_at": self.paused_at,
            "last_error": self.last_error,
            "dead_letter_reason": self.dead_letter_reason,
            "dead_lettered_at": self.dead_lettered_at,
            "completed_at": self.completed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class ProactiveTriageRecord:
    dedupe_key: str
    issue_id: str
    repo: str
    machine: str
    verdict: str
    reason: str
    evidence: str
    bead_updated_at: str
    triaged_at: float
    snooze_until: float
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dedupe_key": self.dedupe_key,
            "issue_id": self.issue_id,
            "repo": self.repo,
            "machine": self.machine,
            "verdict": self.verdict,
            "reason": self.reason,
            "evidence": self.evidence,
            "bead_updated_at": self.bead_updated_at,
            "triaged_at": self.triaged_at,
            "snooze_until": self.snooze_until,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class ProactiveProposalRecord:
    dedupe_key: str
    kind: str
    issue_id: str
    title: str
    priority: int
    repo: str
    repo_path: str
    machine: str
    recommended_model: str
    tier_reason: str
    status: str
    delivered: bool
    fallback_target: str
    verdict: str
    reason: str
    alert_id: str
    lane_id: str
    proposed_at: float
    updated_at: float
    resolved_at: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dedupe_key": self.dedupe_key,
            "kind": self.kind,
            "issue_id": self.issue_id,
            "title": self.title,
            "priority": self.priority,
            "repo": self.repo,
            "repo_path": self.repo_path,
            "machine": self.machine,
            "recommended_model": self.recommended_model,
            "tier_reason": self.tier_reason,
            "status": self.status,
            "delivered": self.delivered,
            "fallback_target": self.fallback_target,
            "verdict": self.verdict,
            "reason": self.reason,
            "alert_id": self.alert_id,
            "lane_id": self.lane_id,
            "proposed_at": self.proposed_at,
            "updated_at": self.updated_at,
            "resolved_at": self.resolved_at,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class AgentTaskRecord:
    id: int
    lane_id: str
    role: str
    stage: str
    action: str
    attempt: int
    model: str
    pane_id: str | None
    status: str
    outcome: str | None
    started_at: float
    ended_at: float | None
    meta: dict[str, Any]
    machine: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "lane_id": self.lane_id,
            "role": self.role,
            "stage": self.stage,
            "action": self.action,
            "attempt": self.attempt,
            "model": self.model,
            "pane_id": self.pane_id,
            "status": self.status,
            "outcome": self.outcome,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "meta": self.meta,
        }
        if self.machine:
            out["machine"] = self.machine
        return out


@dataclass(frozen=True)
class TokenUsageRecord:
    id: int
    lane_id: str
    scope: str
    runtime: str
    role: str
    model: str
    session_id: str
    status: str
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    reasoning_tokens: int
    api_calls: int
    cost_usd: float | None
    source: str
    recorded_at: float
    machine: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "lane_id": self.lane_id,
            "scope": self.scope,
            "runtime": self.runtime,
            "role": self.role,
            "model": self.model,
            "session_id": self.session_id,
            "status": self.status,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "api_calls": self.api_calls,
            "cost_usd": self.cost_usd,
            "source": self.source,
            "recorded_at": self.recorded_at,
        }
        if self.machine:
            out["machine"] = self.machine
        return out


@dataclass(frozen=True)
class PipelineChangeRecord:
    version: str
    parent_version: str | None
    factory_git_sha: str | None
    prompts_hash: str
    gates_hash: str
    experiments_hash: str
    summary: str
    meta: dict[str, Any]
    first_seen_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "parent_version": self.parent_version,
            "factory_git_sha": self.factory_git_sha,
            "prompts_hash": self.prompts_hash,
            "gates_hash": self.gates_hash,
            "experiments_hash": self.experiments_hash,
            "summary": self.summary,
            "meta": self.meta,
            "first_seen_at": self.first_seen_at,
        }


@dataclass(frozen=True)
class AdvisorRunRecord:
    id: int
    created_at: float
    since_spec: str
    repo_filter: str | None
    pipeline_version: str | None
    jev_decision: dict[str, Any]
    llm_model: str | None
    llm_session_id: str | None
    status: str
    digest: str
    recommendations: list[dict[str, Any]]
    filed_beads: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "since_spec": self.since_spec,
            "repo_filter": self.repo_filter,
            "pipeline_version": self.pipeline_version,
            "jev_decision": self.jev_decision,
            "llm_model": self.llm_model,
            "llm_session_id": self.llm_session_id,
            "status": self.status,
            "digest": self.digest,
            "recommendations": self.recommendations,
            "filed_beads": self.filed_beads,
        }


@dataclass(frozen=True)
class EventRecord:
    id: int
    lane_id: str | None
    kind: str
    payload: dict[str, Any]
    created_at: float
    machine: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "lane_id": self.lane_id,
            "kind": self.kind,
            "payload": self.payload,
            "created_at": self.created_at,
        }
        if self.machine:
            out["machine"] = self.machine
        return out


RELEASE_TERMINAL_STATUSES: tuple[str, ...] = ("ci_green", "deployed", "skipped")


@dataclass
class ReleaseRecord:
    release_id: str
    lane_id: str | None
    issue_id: str | None
    repo_root: str
    repo_name: str
    repo_slug: str | None
    base_branch: str
    commit_sha: str
    pr_number: int | None
    pr_url: str | None
    tag: str | None
    status: str
    ci_state: str
    ci_checks: dict[str, str]
    failed_checks: list[str]
    risk_flags: list[str]
    stages: list[dict[str, Any]]
    current_stage_idx: int
    deploy_mode: str
    deploy_pid: int | None
    deploy_log_path: str | None
    kube_pr_number: int | None
    kube_pr_url: str | None
    kube_merge_sha: str | None
    previous_pins: dict[str, str]
    rollback_cmd: str | None
    rollout_detail: str | None
    last_notified_key: str | None
    error_summary: str | None
    created_at: float
    updated_at: float
    completed_at: float | None
    machine: str = ""
    deploy_boot_id: str | None = None
    verifying_rollout_started_at: float | None = None

    @property
    def current_stage(self) -> dict[str, Any] | None:
        if 0 <= self.current_stage_idx < len(self.stages):
            stage = self.stages[self.current_stage_idx]
            return stage if isinstance(stage, dict) else None
        return None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "release_id": self.release_id,
            "lane_id": self.lane_id,
            "issue_id": self.issue_id,
            "repo_root": self.repo_root,
            "repo_name": self.repo_name,
            "repo_slug": self.repo_slug,
            "base_branch": self.base_branch,
            "commit_sha": self.commit_sha,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "tag": self.tag,
            "status": self.status,
            "ci_state": self.ci_state,
            "ci_checks": dict(self.ci_checks),
            "failed_checks": list(self.failed_checks),
            "risk_flags": list(self.risk_flags),
            "stages": list(self.stages),
            "current_stage_idx": self.current_stage_idx,
            "deploy_mode": self.deploy_mode,
            "deploy_pid": self.deploy_pid,
            "deploy_boot_id": self.deploy_boot_id,
            "deploy_log_path": self.deploy_log_path,
            "kube_pr_number": self.kube_pr_number,
            "kube_pr_url": self.kube_pr_url,
            "kube_merge_sha": self.kube_merge_sha,
            "previous_pins": dict(self.previous_pins),
            "rollback_cmd": self.rollback_cmd,
            "rollout_detail": self.rollout_detail,
            "verifying_rollout_started_at": self.verifying_rollout_started_at,
            "last_notified_key": self.last_notified_key,
            "error_summary": self.error_summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }
        if self.machine:
            out["machine"] = self.machine
        return out


@dataclass(frozen=True)
class SkillObservationRecord:
    id: int
    task_hash: str
    run_id: str
    attempt_id: str
    retry_round: int
    source: str
    runtime: str
    role: str
    model: str
    effort: str
    session_hash: str
    parent_session_hash: str
    skill_id: str
    skill_revision: str
    skill_tier: str
    evidence_kind: str
    measurement_status: str
    read_count: int
    outcome: str
    elapsed_ms: int | None
    tool_calls: int | None
    input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_hash": self.task_hash,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "retry_round": self.retry_round,
            "source": self.source,
            "runtime": self.runtime,
            "role": self.role,
            "model": self.model,
            "effort": self.effort,
            "session_hash": self.session_hash,
            "parent_session_hash": self.parent_session_hash,
            "skill_id": self.skill_id,
            "skill_revision": self.skill_revision,
            "skill_tier": self.skill_tier,
            "evidence_kind": self.evidence_kind,
            "measurement_status": self.measurement_status,
            "read_count": self.read_count,
            "outcome": self.outcome,
            "elapsed_ms": self.elapsed_ms,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class SkillAttemptTotalRecord:
    attempt_id: str
    task_hash: str
    run_id: str
    retry_round: int
    source: str
    runtime: str
    role: str
    model: str
    effort: str
    measurement_status: str
    outcome: str
    elapsed_ms: int | None
    tool_calls: int | None
    input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "task_hash": self.task_hash,
            "run_id": self.run_id,
            "retry_round": self.retry_round,
            "source": self.source,
            "runtime": self.runtime,
            "role": self.role,
            "model": self.model,
            "effort": self.effort,
            "measurement_status": self.measurement_status,
            "outcome": self.outcome,
            "elapsed_ms": self.elapsed_ms,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class SkillEvaluationRecord:
    eval_id: str
    tier: int
    source: str
    skill_id: str
    skill_revision: str
    peer_skill_id: str
    peer_skill_revision: str
    runtime: str
    model: str
    effort: str
    method: str
    status: str
    blocked_reason: str
    verdict: str
    sample_size: int
    pass_delta_pp: float | None
    median_elapsed_delta_ms: float | None
    median_token_delta: float | None
    disagreement_count: int
    expected_loads: int
    missed_loads: int
    unexpected_loads: int
    explicit_loads: int
    deterministic_pass: bool | None
    rubric_verdict: str
    metrics: dict[str, Any]
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": self.eval_id,
            "tier": self.tier,
            "source": self.source,
            "skill_id": self.skill_id,
            "skill_revision": self.skill_revision,
            "peer_skill_id": self.peer_skill_id,
            "peer_skill_revision": self.peer_skill_revision,
            "runtime": self.runtime,
            "model": self.model,
            "effort": self.effort,
            "method": self.method,
            "status": self.status,
            "blocked_reason": self.blocked_reason,
            "verdict": self.verdict,
            "sample_size": self.sample_size,
            "pass_delta_pp": self.pass_delta_pp,
            "median_elapsed_delta_ms": self.median_elapsed_delta_ms,
            "median_token_delta": self.median_token_delta,
            "disagreement_count": self.disagreement_count,
            "expected_loads": self.expected_loads,
            "missed_loads": self.missed_loads,
            "unexpected_loads": self.unexpected_loads,
            "explicit_loads": self.explicit_loads,
            "deterministic_pass": self.deterministic_pass,
            "rubric_verdict": self.rubric_verdict,
            "metrics": dict(self.metrics),
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class AlertRecord:
    alert_id: str
    lane_id: str | None
    source: str
    title: str
    body: str | None
    sound: str | None
    status: str
    created_at: float
    updated_at: float
    resolved_at: float | None = None
    resolved_by: str | None = None
    machine: str = ""
    issue_id: str = ""
    repo: str = ""
    repo_path: str = ""
    dedupe_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = {
            "alert_id": self.alert_id,
            "lane_id": self.lane_id,
            "source": self.source,
            "title": self.title,
            "body": self.body,
            "sound": self.sound,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "resolved_at": self.resolved_at,
            "resolved_by": self.resolved_by,
        }
        if self.machine:
            out["machine"] = self.machine
        if self.issue_id:
            out["issue_id"] = self.issue_id
        if self.repo:
            out["repo"] = self.repo
        if self.repo_path:
            out["repo_path"] = self.repo_path
        if self.dedupe_key:
            out["dedupe_key"] = self.dedupe_key
        return out


@dataclass(frozen=True)
class PermissionRequestRecord:
    request_id: str
    machine: str
    workspace_id: str
    space_name: str
    lane_id: str
    repo_name: str
    stage: str
    role: str
    pane_id: str
    agent_name: str
    prompt_kind: str
    tool_kind: str
    requested_action: str
    normalized_pattern: str
    suggested_rule: str
    bypass_sandbox: bool
    excerpt: str
    status: str
    outcome: str
    requested_at: float
    resolved_at: float | None = None
    wait_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "machine": self.machine,
            "workspace_id": self.workspace_id,
            "space_name": self.space_name,
            "lane_id": self.lane_id,
            "repo_name": self.repo_name,
            "stage": self.stage,
            "role": self.role,
            "pane_id": self.pane_id,
            "agent_name": self.agent_name,
            "prompt_kind": self.prompt_kind,
            "tool_kind": self.tool_kind,
            "requested_action": self.requested_action,
            "normalized_pattern": self.normalized_pattern,
            "suggested_rule": self.suggested_rule,
            "bypass_sandbox": self.bypass_sandbox,
            "excerpt": self.excerpt,
            "status": self.status,
            "outcome": self.outcome,
            "requested_at": self.requested_at,
            "resolved_at": self.resolved_at,
            "wait_seconds": self.wait_seconds,
        }


@dataclass(frozen=True)
class AgyStartupErrorRecord:
    error_id: str
    machine: str
    agy_version: str
    lane_id: str | None
    issue_id: str
    repo_name: str
    stage: str
    role: str
    pane_id: str
    error_kind: str
    expected_model: str
    propagated_model_label: str
    model_flag_failed: int
    model_resolution_errors: int
    network_timeouts: int
    ccpa_fallback: bool
    recovered: bool
    attempts: int
    err_sig: str
    log_path: str
    excerpt: str
    created_at: float
    resolved_at: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_id": self.error_id,
            "machine": self.machine,
            "agy_version": self.agy_version,
            "lane_id": self.lane_id,
            "issue_id": self.issue_id,
            "repo_name": self.repo_name,
            "stage": self.stage,
            "role": self.role,
            "pane_id": self.pane_id,
            "error_kind": self.error_kind,
            "expected_model": self.expected_model,
            "propagated_model_label": self.propagated_model_label,
            "model_flag_failed": self.model_flag_failed,
            "model_resolution_errors": self.model_resolution_errors,
            "network_timeouts": self.network_timeouts,
            "ccpa_fallback": self.ccpa_fallback,
            "recovered": self.recovered,
            "attempts": self.attempts,
            "err_sig": self.err_sig,
            "log_path": self.log_path,
            "excerpt": self.excerpt,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, default_machine: str = "") -> AgyStartupErrorRecord:
        meta_raw = raw.get("meta")
        meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
        resolved_raw = raw.get("resolved_at")
        resolved_at = float(resolved_raw) if isinstance(resolved_raw, (int, float)) else None
        lane_raw = raw.get("lane_id")
        return cls(
            error_id=str(raw.get("error_id") or ""),
            machine=str(raw.get("machine") or default_machine or "").strip(),
            agy_version=str(raw.get("agy_version") or "").strip(),
            lane_id=str(lane_raw) if lane_raw else None,
            issue_id=str(raw.get("issue_id") or ""),
            repo_name=str(raw.get("repo_name") or ""),
            stage=str(raw.get("stage") or ""),
            role=str(raw.get("role") or ""),
            pane_id=str(raw.get("pane_id") or ""),
            error_kind=str(raw.get("error_kind") or "startup_blocked"),
            expected_model=str(raw.get("expected_model") or ""),
            propagated_model_label=str(raw.get("propagated_model_label") or ""),
            model_flag_failed=int(raw.get("model_flag_failed") or 0),
            model_resolution_errors=int(raw.get("model_resolution_errors") or 0),
            network_timeouts=int(raw.get("network_timeouts") or 0),
            ccpa_fallback=bool(raw.get("ccpa_fallback")),
            recovered=bool(raw.get("recovered")),
            attempts=int(raw.get("attempts") or 1),
            err_sig=str(raw.get("err_sig") or ""),
            log_path=str(raw.get("log_path") or ""),
            excerpt=str(raw.get("excerpt") or ""),
            created_at=float(raw.get("created_at") or 0.0),
            resolved_at=resolved_at,
            meta=meta,
        )


def _is_sqlite_readonly_open_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "unable to open database file",
            "readonly",
            "read-only",
        )
    )


_SQLITE_SYNCHRONOUS_MODES = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})


def _sqlite_synchronous_mode() -> str:
    raw = os.environ.get("FACTORY_SQLITE_SYNCHRONOUS", "").strip().upper()
    return raw if raw in _SQLITE_SYNCHRONOUS_MODES else "FULL"


class FactoryLedger:
    def __init__(self, db_path: Path | None = None, *, read_only: bool = False) -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        self.read_only = bool(read_only)
        if not self.read_only:
            _ensure_private_dir(self.db_path.parent)
            self._init_db()

    def _require_writable(self) -> None:
        if self.read_only:
            raise PermissionError("FactoryLedger is opened in read-only mode")

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            if not self.db_path.exists():
                raise FileNotFoundError(str(self.db_path))
            resolved_quoted = urllib.parse.quote(str(self.db_path.resolve()))

            def _open_ro(uri: str) -> sqlite3.Connection:
                c = sqlite3.connect(uri, uri=True, timeout=20.0)
                try:
                    c.row_factory = sqlite3.Row
                    c.execute("PRAGMA busy_timeout=20000")
                    c.execute("PRAGMA query_only=ON")
                    c.execute("PRAGMA schema_version").fetchone()
                except Exception:
                    c.close()
                    raise
                return c

            try:
                conn = _open_ro(f"file:{resolved_quoted}?mode=ro")
            except sqlite3.OperationalError as exc:
                if not _is_sqlite_readonly_open_error(exc):
                    raise
                conn = _open_ro(f"file:{resolved_quoted}?mode=ro&immutable=1")
            try:
                yield conn
            finally:
                conn.close()
            return
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute(f"PRAGMA synchronous={_sqlite_synchronous_mode()}")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            self._migrate_db(conn)
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _migrate_db(conn: sqlite3.Connection) -> None:
        existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(lanes)").fetchall()}
        for col_name, col_def in _LANE_MIGRATIONS:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE lanes ADD COLUMN {col_name} {col_def}")
        alert_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(alerts)").fetchall()}
        for col_name, col_def in _ALERT_MIGRATIONS:
            if col_name not in alert_cols:
                conn.execute(f"ALTER TABLE alerts ADD COLUMN {col_name} {col_def}")
        wiki_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(wiki_queue)").fetchall()}
        for col_name, col_def in _WIKI_QUEUE_MIGRATIONS:
            if col_name not in wiki_cols:
                conn.execute(f"ALTER TABLE wiki_queue ADD COLUMN {col_name} {col_def}")
        release_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(releases)").fetchall()}
        for col_name, col_def in _RELEASE_MIGRATIONS:
            if col_name not in release_cols:
                conn.execute(f"ALTER TABLE releases ADD COLUMN {col_name} {col_def}")
        dp_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(dispatch_pipelines)").fetchall()}
        for col_name, col_def in _DISPATCH_PIPELINE_MIGRATIONS:
            if col_name not in dp_cols:
                conn.execute(f"ALTER TABLE dispatch_pipelines ADD COLUMN {col_name} {col_def}")
        di_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(dispatch_items)").fetchall()}
        for col_name, col_def in _DISPATCH_ITEM_MIGRATIONS:
            if col_name not in di_cols:
                conn.execute(f"ALTER TABLE dispatch_items ADD COLUMN {col_name} {col_def}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_issue_status ON alerts (issue_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_dedupe_status ON alerts (dedupe_key, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_pipelines_status ON dispatch_pipelines (status, updated_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_items_status ON dispatch_items (status, next_attempt_at, priority, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_items_pipeline ON dispatch_items (pipeline_id, stage_order, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_items_issue ON dispatch_items (issue_id, repo)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_items_lane ON dispatch_items (lane_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_items_lease ON dispatch_items (status, lease_expires_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_niche_promotions_issue ON niche_promotions (repo, issue_id)")

    @staticmethod
    def _parse_json(raw: Any, default: Any) -> Any:
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, type(default)):
                return parsed
        except ValueError:
            pass
        return default

    @staticmethod
    def _row_to_lane(row: sqlite3.Row) -> LaneRecord:
        keys = set(row.keys())
        return LaneRecord(
            lane_id=row["lane_id"],
            issue_id=row["issue_id"],
            repo_root=row["repo_root"],
            repo_name=row["repo_name"],
            worktree_path=row["worktree_path"],
            branch=row["branch"],
            base_branch=row["base_branch"],
            base_sha=row["base_sha"],
            delivery_mode=row["delivery_mode"],
            delivery_style=row["delivery_style"],
            lane_count=row["lane_count"],
            builder_model=row["builder_model"],
            workspace_id=row["workspace_id"],
            orch_pane=row["orch_pane"],
            brain_pane=row["brain_pane"],
            build_pane=row["build_pane"],
            pi_run_id=row["pi_run_id"],
            stage=row["stage"],
            status=row["status"],
            repair_rounds=row["repair_rounds"],
            finding_counts=json.loads(row["finding_counts_json"] or "{}"),
            ceo_wakes=row["ceo_wakes"],
            human_escalations=row["human_escalations"],
            jev_overrides=row["jev_overrides"],
            first_pass_accept=row["first_pass_accept"],
            last_candidate_sha=row["last_candidate_sha"],
            last_ceo_wake_key=row["last_ceo_wake_key"],
            blocker_summary=row["blocker_summary"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            pipeline_version=row["pipeline_version"] if "pipeline_version" in keys else None,
            pipeline_meta=FactoryLedger._parse_json(row["pipeline_meta_json"], {}) if "pipeline_meta_json" in keys else {},
            failure_category=row["failure_category"] if "failure_category" in keys else None,
            experiments=FactoryLedger._parse_json(row["experiment_json"], {}) if "experiment_json" in keys else {},
            prompt_variant=row["prompt_variant"] if "prompt_variant" in keys else None,
            last_ceo_wake_at=row["last_ceo_wake_at"] if "last_ceo_wake_at" in keys else None,
            ceo_wake_retries=int(row["ceo_wake_retries"] or 0) if "ceo_wake_retries" in keys else 0,
            ceo_wake_pending=int(row["ceo_wake_pending"] or 0) if "ceo_wake_pending" in keys else 0,
        )

    def create_lane(
        self,
        *,
        lane_id: str,
        issue_id: str,
        repo_root: str,
        repo_name: str,
        worktree_path: str,
        branch: str,
        base_branch: str,
        base_sha: str,
        delivery_mode: str,
        delivery_style: str,
        lane_count: int,
        builder_model: str,
        workspace_id: str | None = None,
        orch_pane: str | None = None,
        brain_pane: str | None = None,
        build_pane: str | None = None,
        pi_run_id: str | None = None,
        pipeline_version: str | None = None,
        pipeline_meta: dict[str, Any] | None = None,
        failure_category: str | None = None,
        experiments: dict[str, str] | None = None,
        prompt_variant: str | None = None,
    ) -> LaneRecord:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lanes (
                    lane_id, issue_id, repo_root, repo_name, worktree_path, branch,
                    base_branch, base_sha, delivery_mode, delivery_style, lane_count,
                    builder_model, workspace_id, orch_pane, brain_pane, build_pane,
                    pi_run_id, stage, status, pipeline_version, pipeline_meta_json,
                    failure_category, experiment_json, prompt_variant, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'plan', 'RUN', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lane_id, issue_id, repo_root, repo_name, worktree_path, branch,
                    base_branch, base_sha, delivery_mode, delivery_style, lane_count,
                    builder_model, workspace_id, orch_pane, brain_pane, build_pane,
                    pi_run_id, pipeline_version, json.dumps(pipeline_meta or {}, sort_keys=True),
                    failure_category, json.dumps(experiments or {}, sort_keys=True), prompt_variant,
                    now, now,
                ),
            )
            row = conn.execute("SELECT * FROM lanes WHERE lane_id = ?", (lane_id,)).fetchone()
        return self._row_to_lane(row)

    def get_lane(self, lane_id: str) -> LaneRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM lanes WHERE lane_id = ?", (lane_id,)).fetchone()
        return self._row_to_lane(row) if row else None

    def list_lanes(self, *, active_only: bool = False) -> list[LaneRecord]:
        query = "SELECT * FROM lanes"
        if active_only:
            query += " WHERE status NOT IN ('DONE', 'CLEANED', 'CANCELLED')"
        query += " ORDER BY created_at ASC"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_lane(r) for r in rows]

    def active_lane_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM lanes WHERE status NOT IN ('DONE', 'CLEANED', 'CANCELLED', 'HELD')"
            ).fetchone()
        return int(row["n"])

    def held_lane_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM lanes WHERE status = 'HELD'"
            ).fetchone()
        return int(row["n"])

    def update_lane(self, lane_id: str, **fields: Any) -> LaneRecord:
        allowed = {
            "workspace_id", "orch_pane", "brain_pane", "build_pane", "pi_run_id",
            "stage", "status", "repair_rounds", "finding_counts", "ceo_wakes",
            "human_escalations", "jev_overrides", "first_pass_accept",
            "last_candidate_sha", "last_ceo_wake_key", "last_ceo_wake_at",
            "ceo_wake_retries", "ceo_wake_pending", "blocker_summary",
            "builder_model", "completed_at", "pipeline_version", "pipeline_meta",
            "failure_category", "experiments", "prompt_variant", "base_sha",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported lane field: {k}")
            if k == "base_sha":
                if not isinstance(v, str) or not v.strip():
                    raise ValueError("base_sha must be a non-empty string.")
                updates[k] = v.strip()
            elif k == "finding_counts":
                updates["finding_counts_json"] = json.dumps(v, sort_keys=True)
            elif k == "pipeline_meta":
                updates["pipeline_meta_json"] = json.dumps(v or {}, sort_keys=True)
            elif k == "experiments":
                updates["experiment_json"] = json.dumps(v or {}, sort_keys=True)
            else:
                updates[k] = v
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [lane_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE lanes SET {cols} WHERE lane_id = ?", values)
            row = conn.execute("SELECT * FROM lanes WHERE lane_id = ?", (lane_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown lane: {lane_id}")
        return self._row_to_lane(row)

    def record_event(self, kind: str, payload: dict[str, Any], lane_id: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (lane_id, kind, json.dumps(payload, sort_keys=True), time.time()),
            )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> EventRecord:
        payload: dict[str, Any] = {}
        raw = row["payload_json"]
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                payload = {}
        return EventRecord(
            id=int(row["id"]),
            lane_id=row["lane_id"],
            kind=row["kind"],
            payload=payload,
            created_at=float(row["created_at"]),
        )

    def list_events(
        self,
        *,
        lane_id: str | None = None,
        kind: str | None = None,
        since: float | None = None,
        limit: int | None = None,
    ) -> list[EventRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        query = "SELECT id, lane_id, kind, payload_json, created_at FROM events"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        if limit is not None and limit > 0:
            query += " ORDER BY created_at DESC, id DESC LIMIT ?"
            params.append(int(limit))
            with self._connect() as conn:
                rows = conn.execute(query, params).fetchall()
            rows.reverse()
            return [self._row_to_event(r) for r in rows]
        query += " ORDER BY created_at ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_event(r) for r in rows]

    def acquire_lock(self, name: str, holder: str) -> tuple[bool, str]:
        """Atomically acquire a named global lock (e.g. 'wiki' or 'merge:<repo>')."""
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT holder FROM locks WHERE name = ?", (name,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO locks (name, holder, acquired_at) VALUES (?, ?, ?)",
                    (name, holder, now),
                )
                return True, holder
            if row["holder"] == holder:
                return True, holder
            return False, str(row["holder"])

    def release_lock(self, name: str, holder: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM locks WHERE name = ? AND holder = ?", (name, holder))
            return cur.rowcount > 0

    def lock_status(self, name: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT name, holder, acquired_at FROM locks WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def list_locks(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT name, holder, acquired_at FROM locks ORDER BY name ASC").fetchall()
        return [
            {
                "name": str(row["name"]),
                "holder": str(row["holder"]),
                "acquired_at": float(row["acquired_at"]),
            }
            for row in rows
        ]

    def delete_lock(self, name: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM locks WHERE name = ?", (name,))
            return cur.rowcount > 0

    def get_runtime_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM runtime_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_runtime_meta(self, key: str, value: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runtime_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), ts),
            )

    @staticmethod
    def _row_to_agent_task(row: sqlite3.Row) -> AgentTaskRecord:
        return AgentTaskRecord(
            id=int(row["id"]),
            lane_id=str(row["lane_id"]),
            role=str(row["role"]),
            stage=str(row["stage"]),
            action=str(row["action"]),
            attempt=int(row["attempt"]),
            model=str(row["model"]),
            pane_id=row["pane_id"],
            status=str(row["status"]),
            outcome=row["outcome"],
            started_at=float(row["started_at"]),
            ended_at=float(row["ended_at"]) if row["ended_at"] is not None else None,
            meta=FactoryLedger._parse_json(row["meta_json"], {}),
        )

    def start_agent_task(
        self,
        *,
        lane_id: str,
        role: str,
        stage: str,
        action: str,
        model: str,
        attempt: int = 1,
        pane_id: str | None = None,
        meta: dict[str, Any] | None = None,
        started_at: float | None = None,
    ) -> AgentTaskRecord:
        ts = started_at if started_at is not None else time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO agent_tasks (
                    lane_id, role, stage, action, attempt, model, pane_id,
                    status, outcome, started_at, ended_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', NULL, ?, NULL, ?)
                """,
                (lane_id, role, stage, action, attempt, model, pane_id, ts, json.dumps(meta or {}, sort_keys=True)),
            )
            row = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_agent_task(row)

    def finish_agent_task(
        self,
        task_id: int,
        *,
        status: str = "completed",
        outcome: str | None = None,
        ended_at: float | None = None,
        meta: dict[str, Any] | None = None,
    ) -> AgentTaskRecord:
        ts = ended_at if ended_at is not None else time.time()
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if existing is None:
                raise KeyError(f"Unknown agent_task: {task_id}")
            merged_meta = self._parse_json(existing["meta_json"], {})
            if meta:
                merged_meta.update(meta)
            conn.execute(
                "UPDATE agent_tasks SET status = ?, outcome = ?, ended_at = ?, meta_json = ? WHERE id = ?",
                (status, outcome, ts, json.dumps(merged_meta, sort_keys=True), task_id),
            )
            row = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_agent_task(row)

    def finish_open_agent_tasks(
        self,
        lane_id: str,
        *,
        role: str | None = None,
        stage: str | None = None,
        status: str = "completed",
        outcome: str | None = None,
        ended_at: float | None = None,
    ) -> int:
        ts = ended_at if ended_at is not None else time.time()
        clauses = ["lane_id = ?", "status = 'running'"]
        params: list[Any] = [status, outcome, ts, lane_id]
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage)
        query = f"UPDATE agent_tasks SET status = ?, outcome = COALESCE(outcome, ?), ended_at = ? WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            cur = conn.execute(query, params)
            return cur.rowcount

    def list_agent_tasks(
        self,
        *,
        lane_id: str | None = None,
        since: float | None = None,
    ) -> list[AgentTaskRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        query = "SELECT * FROM agent_tasks"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY started_at ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_agent_task(r) for r in rows]

    @staticmethod
    def _row_to_token_usage(row: sqlite3.Row) -> TokenUsageRecord:
        return TokenUsageRecord(
            id=int(row["id"]),
            lane_id=str(row["lane_id"]),
            scope=str(row["scope"]),
            runtime=str(row["runtime"]),
            role=str(row["role"]),
            model=str(row["model"]),
            session_id=str(row["session_id"]),
            status=str(row["status"]),
            input_tokens=int(row["input_tokens"]),
            cache_read_tokens=int(row["cache_read_tokens"]),
            cache_write_tokens=int(row["cache_write_tokens"]),
            output_tokens=int(row["output_tokens"]),
            reasoning_tokens=int(row["reasoning_tokens"]),
            api_calls=int(row["api_calls"]),
            cost_usd=float(row["cost_usd"]) if row["cost_usd"] is not None else None,
            source=str(row["source"]),
            recorded_at=float(row["recorded_at"]),
        )

    def upsert_token_usage(
        self,
        *,
        lane_id: str = "",
        scope: str,
        runtime: str,
        role: str,
        model: str,
        session_id: str = "",
        status: str = "observed",
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        api_calls: int = 0,
        cost_usd: float | None = None,
        source: str = "none",
        recorded_at: float | None = None,
    ) -> TokenUsageRecord:
        ts = recorded_at if recorded_at is not None else time.time()
        norm_lane = lane_id or ""
        norm_session = session_id or ""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO token_usage (
                    lane_id, scope, runtime, role, model, session_id, status,
                    input_tokens, cache_read_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, api_calls, cost_usd, source, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lane_id, scope, runtime, role, model, session_id) DO UPDATE SET
                    status = excluded.status,
                    input_tokens = excluded.input_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens,
                    reasoning_tokens = excluded.reasoning_tokens,
                    api_calls = excluded.api_calls,
                    cost_usd = excluded.cost_usd,
                    source = excluded.source,
                    recorded_at = excluded.recorded_at
                """,
                (
                    norm_lane, scope, runtime, role, model, norm_session, status,
                    int(input_tokens), int(cache_read_tokens), int(cache_write_tokens),
                    int(output_tokens), int(reasoning_tokens), int(api_calls),
                    cost_usd, source, ts,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM token_usage
                WHERE lane_id = ? AND scope = ? AND runtime = ? AND role = ? AND model = ? AND session_id = ?
                """,
                (norm_lane, scope, runtime, role, model, norm_session),
            ).fetchone()
        return self._row_to_token_usage(row)

    def record_token_usage(
        self,
        *,
        lane_id: str = "",
        scope: str,
        runtime: str,
        role: str,
        model: str,
        session_id: str = "",
        status: str = "observed",
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        api_calls: int = 0,
        cost_usd: float | None = None,
        source: str = "none",
        recorded_at: float | None = None,
    ) -> TokenUsageRecord:
        return self.upsert_token_usage(
            lane_id=lane_id,
            scope=scope,
            runtime=runtime,
            role=role,
            model=model,
            session_id=session_id,
            status=status,
            input_tokens=input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            api_calls=api_calls,
            cost_usd=cost_usd,
            source=source,
            recorded_at=recorded_at,
        )

    def list_token_usage(
        self,
        *,
        lane_id: str | None = None,
        scope: str | None = None,
        since: float | None = None,
    ) -> list[TokenUsageRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        if since is not None:
            clauses.append("recorded_at >= ?")
            params.append(since)
        query = "SELECT * FROM token_usage"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY recorded_at ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_token_usage(r) for r in rows]

    def delete_unobserved_token_usage(self, lane_id: str, role: str, *, scope: str = "lane_agent") -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM token_usage WHERE lane_id = ? AND scope = ? AND role = ? AND status = 'unobserved'",
                (lane_id or "", scope, role),
            )
            return cur.rowcount

    @staticmethod
    def _row_to_pipeline_change(row: sqlite3.Row) -> PipelineChangeRecord:
        return PipelineChangeRecord(
            version=str(row["version"]),
            parent_version=row["parent_version"],
            factory_git_sha=row["factory_git_sha"],
            prompts_hash=str(row["prompts_hash"]),
            gates_hash=str(row["gates_hash"]),
            experiments_hash=str(row["experiments_hash"]),
            summary=str(row["summary"]),
            meta=FactoryLedger._parse_json(row["meta_json"], {}),
            first_seen_at=float(row["first_seen_at"]),
        )

    def upsert_pipeline_change(
        self,
        *,
        version: str,
        parent_version: str | None,
        factory_git_sha: str | None,
        prompts_hash: str,
        gates_hash: str,
        experiments_hash: str,
        summary: str,
        meta: dict[str, Any] | None = None,
        first_seen_at: float | None = None,
    ) -> PipelineChangeRecord:
        ts = first_seen_at if first_seen_at is not None else time.time()
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM pipeline_changes WHERE version = ?", (version,)).fetchone()
            if existing is not None:
                return self._row_to_pipeline_change(existing)
            conn.execute(
                """
                INSERT INTO pipeline_changes (
                    version, parent_version, factory_git_sha, prompts_hash, gates_hash,
                    experiments_hash, summary, meta_json, first_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version,
                    parent_version,
                    factory_git_sha,
                    prompts_hash,
                    gates_hash,
                    experiments_hash,
                    summary,
                    json.dumps(meta or {}, sort_keys=True),
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM pipeline_changes WHERE version = ?", (version,)).fetchone()
        return self._row_to_pipeline_change(row)

    def list_pipeline_changes(self) -> list[PipelineChangeRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM pipeline_changes ORDER BY first_seen_at ASC, version ASC").fetchall()
        return [self._row_to_pipeline_change(r) for r in rows]

    @staticmethod
    def _row_to_advisor_run(row: sqlite3.Row) -> AdvisorRunRecord:
        return AdvisorRunRecord(
            id=int(row["id"]),
            created_at=float(row["created_at"]),
            since_spec=str(row["since_spec"]),
            repo_filter=row["repo_filter"],
            pipeline_version=row["pipeline_version"],
            jev_decision=FactoryLedger._parse_json(row["jev_decision_json"], {}),
            llm_model=row["llm_model"],
            llm_session_id=row["llm_session_id"],
            status=str(row["status"]),
            digest=str(row["digest"]),
            recommendations=FactoryLedger._parse_json(row["recommendations_json"], []),
            filed_beads=FactoryLedger._parse_json(row["filed_beads_json"], []),
        )

    def record_advisor_run(
        self,
        *,
        since_spec: str,
        repo_filter: str | None,
        pipeline_version: str | None,
        jev_decision: dict[str, Any],
        llm_model: str | None,
        llm_session_id: str | None,
        status: str,
        digest: str,
        recommendations: list[dict[str, Any]],
        filed_beads: list[dict[str, Any]] | None = None,
        created_at: float | None = None,
    ) -> AdvisorRunRecord:
        ts = created_at if created_at is not None else time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO advisor_runs (
                    created_at, since_spec, repo_filter, pipeline_version, jev_decision_json,
                    llm_model, llm_session_id, status, digest, recommendations_json, filed_beads_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    since_spec,
                    repo_filter,
                    pipeline_version,
                    json.dumps(jev_decision, sort_keys=True),
                    llm_model,
                    llm_session_id,
                    status,
                    digest,
                    json.dumps(recommendations, sort_keys=True),
                    json.dumps(filed_beads or [], sort_keys=True),
                ),
            )
            row = conn.execute("SELECT * FROM advisor_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_advisor_run(row)

    def update_advisor_filed_beads(self, run_id: int, filed_beads: list[dict[str, Any]]) -> AdvisorRunRecord:
        with self._connect() as conn:
            conn.execute(
                "UPDATE advisor_runs SET filed_beads_json = ? WHERE id = ?",
                (json.dumps(filed_beads, sort_keys=True), run_id),
            )
            row = conn.execute("SELECT * FROM advisor_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown advisor_run: {run_id}")
        return self._row_to_advisor_run(row)

    def list_advisor_runs(self, *, limit: int = 10) -> list[AdvisorRunRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM advisor_runs ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_advisor_run(r) for r in rows]

    @classmethod
    def _row_to_release(cls, row: sqlite3.Row) -> ReleaseRecord:
        return ReleaseRecord(
            release_id=row["release_id"],
            lane_id=row["lane_id"],
            issue_id=row["issue_id"],
            repo_root=row["repo_root"],
            repo_name=row["repo_name"],
            repo_slug=row["repo_slug"],
            base_branch=row["base_branch"],
            commit_sha=row["commit_sha"],
            pr_number=row["pr_number"],
            pr_url=row["pr_url"],
            tag=row["tag"],
            status=row["status"],
            ci_state=row["ci_state"],
            ci_checks=cls._parse_json(row["ci_checks_json"], {}),
            failed_checks=cls._parse_json(row["failed_checks_json"], []),
            risk_flags=cls._parse_json(row["risk_flags_json"], []),
            stages=cls._parse_json(row["stages_json"], []),
            current_stage_idx=int(row["current_stage_idx"] or 0),
            deploy_mode=row["deploy_mode"],
            deploy_pid=row["deploy_pid"],
            deploy_log_path=row["deploy_log_path"],
            kube_pr_number=row["kube_pr_number"],
            kube_pr_url=row["kube_pr_url"],
            kube_merge_sha=row["kube_merge_sha"],
            previous_pins=cls._parse_json(row["previous_pins_json"], {}),
            rollback_cmd=row["rollback_cmd"],
            rollout_detail=row["rollout_detail"],
            last_notified_key=row["last_notified_key"],
            error_summary=row["error_summary"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            completed_at=float(row["completed_at"]) if row["completed_at"] is not None else None,
            deploy_boot_id=row["deploy_boot_id"] if "deploy_boot_id" in row.keys() else None,
            verifying_rollout_started_at=(
                float(row["verifying_rollout_started_at"])
                if "verifying_rollout_started_at" in row.keys() and row["verifying_rollout_started_at"] is not None
                else None
            ),
        )

    def create_release(
        self,
        *,
        release_id: str,
        repo_root: str,
        repo_name: str,
        commit_sha: str,
        base_branch: str = "main",
        lane_id: str | None = None,
        issue_id: str | None = None,
        repo_slug: str | None = None,
        pr_number: int | None = None,
        pr_url: str | None = None,
        tag: str | None = None,
        status: str = "post_merge_ci",
        ci_state: str = "pending",
        risk_flags: list[str] | None = None,
        stages: list[dict[str, Any]] | None = None,
        deploy_mode: str = "none",
    ) -> ReleaseRecord:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO releases (
                    release_id, lane_id, issue_id, repo_root, repo_name, repo_slug,
                    base_branch, commit_sha, pr_number, pr_url, tag, status, ci_state,
                    ci_checks_json, failed_checks_json, risk_flags_json, stages_json,
                    current_stage_idx, deploy_mode, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '[]', ?, ?, 0, ?, ?, ?)
                """,
                (
                    release_id,
                    lane_id,
                    issue_id,
                    repo_root,
                    repo_name,
                    repo_slug,
                    base_branch,
                    commit_sha,
                    pr_number,
                    pr_url,
                    tag,
                    status,
                    ci_state,
                    json.dumps(risk_flags or [], sort_keys=True),
                    json.dumps(stages or [], sort_keys=True),
                    deploy_mode,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
        return self._row_to_release(row)

    def get_release(self, release_id: str) -> ReleaseRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
        return self._row_to_release(row) if row else None

    def find_release_by_commit(self, repo_name: str, commit_sha: str) -> ReleaseRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM releases WHERE repo_name = ? AND commit_sha = ? ORDER BY created_at DESC LIMIT 1",
                (repo_name, commit_sha),
            ).fetchone()
        return self._row_to_release(row) if row else None

    def list_releases(self, *, active_only: bool = False, limit: int | None = None) -> list[ReleaseRecord]:
        sql = "SELECT * FROM releases"
        params: list[Any] = []
        if active_only:
            placeholders = ", ".join("?" for _ in RELEASE_TERMINAL_STATUSES)
            sql += f" WHERE status NOT IN ({placeholders})"
            params.extend(RELEASE_TERMINAL_STATUSES)
        sql += " ORDER BY created_at DESC"
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_release(r) for r in rows]

    def update_release(self, release_id: str, **fields: Any) -> ReleaseRecord:
        allowed = {
            "repo_slug",
            "pr_number",
            "pr_url",
            "tag",
            "status",
            "ci_state",
            "ci_checks",
            "failed_checks",
            "risk_flags",
            "stages",
            "current_stage_idx",
            "deploy_mode",
            "deploy_pid",
            "deploy_boot_id",
            "deploy_log_path",
            "kube_pr_number",
            "kube_pr_url",
            "kube_merge_sha",
            "previous_pins",
            "rollback_cmd",
            "rollout_detail",
            "verifying_rollout_started_at",
            "last_notified_key",
            "error_summary",
            "completed_at",
        }
        json_cols = {
            "ci_checks": "ci_checks_json",
            "failed_checks": "failed_checks_json",
            "risk_flags": "risk_flags_json",
            "stages": "stages_json",
            "previous_pins": "previous_pins_json",
        }
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported release field: {k}")
            if k in json_cols:
                sets.append(f"{json_cols[k]} = ?")
                vals.append(json.dumps(v, sort_keys=True))
            else:
                sets.append(f"{k} = ?")
                vals.append(v)
        sets.append("updated_at = ?")
        vals.append(time.time())
        vals.append(release_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE releases SET {', '.join(sets)} WHERE release_id = ?", vals)
            row = conn.execute("SELECT * FROM releases WHERE release_id = ?", (release_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown release: {release_id}")
        return self._row_to_release(row)

    @staticmethod
    def _row_to_skill_observation(row: sqlite3.Row) -> SkillObservationRecord:
        return SkillObservationRecord(
            id=int(row["id"]),
            task_hash=str(row["task_hash"]),
            run_id=str(row["run_id"]),
            attempt_id=str(row["attempt_id"]),
            retry_round=int(row["retry_round"]),
            source=str(row["source"]),
            runtime=str(row["runtime"]),
            role=str(row["role"]),
            model=str(row["model"]),
            effort=str(row["effort"]),
            session_hash=str(row["session_hash"]),
            parent_session_hash=str(row["parent_session_hash"]),
            skill_id=str(row["skill_id"]),
            skill_revision=str(row["skill_revision"]),
            skill_tier=str(row["skill_tier"]),
            evidence_kind=str(row["evidence_kind"]),
            measurement_status=str(row["measurement_status"]),
            read_count=int(row["read_count"]),
            outcome=str(row["outcome"]),
            elapsed_ms=int(row["elapsed_ms"]) if row["elapsed_ms"] is not None else None,
            tool_calls=int(row["tool_calls"]) if row["tool_calls"] is not None else None,
            input_tokens=int(row["input_tokens"]) if row["input_tokens"] is not None else None,
            cache_read_tokens=int(row["cache_read_tokens"]) if row["cache_read_tokens"] is not None else None,
            cache_write_tokens=int(row["cache_write_tokens"]) if row["cache_write_tokens"] is not None else None,
            output_tokens=int(row["output_tokens"]) if row["output_tokens"] is not None else None,
            reasoning_tokens=int(row["reasoning_tokens"]) if row["reasoning_tokens"] is not None else None,
            recorded_at=float(row["recorded_at"]),
        )

    @staticmethod
    def _row_to_skill_attempt_total(row: sqlite3.Row) -> SkillAttemptTotalRecord:
        return SkillAttemptTotalRecord(
            attempt_id=str(row["attempt_id"]),
            task_hash=str(row["task_hash"]),
            run_id=str(row["run_id"]),
            retry_round=int(row["retry_round"]),
            source=str(row["source"]),
            runtime=str(row["runtime"]),
            role=str(row["role"]),
            model=str(row["model"]),
            effort=str(row["effort"]),
            measurement_status=str(row["measurement_status"]),
            outcome=str(row["outcome"]),
            elapsed_ms=int(row["elapsed_ms"]) if row["elapsed_ms"] is not None else None,
            tool_calls=int(row["tool_calls"]) if row["tool_calls"] is not None else None,
            input_tokens=int(row["input_tokens"]) if row["input_tokens"] is not None else None,
            cache_read_tokens=int(row["cache_read_tokens"]) if row["cache_read_tokens"] is not None else None,
            cache_write_tokens=int(row["cache_write_tokens"]) if row["cache_write_tokens"] is not None else None,
            output_tokens=int(row["output_tokens"]) if row["output_tokens"] is not None else None,
            reasoning_tokens=int(row["reasoning_tokens"]) if row["reasoning_tokens"] is not None else None,
            recorded_at=float(row["recorded_at"]),
        )

    def _row_to_skill_evaluation(self, row: sqlite3.Row) -> SkillEvaluationRecord:
        det_raw = row["deterministic_pass"]
        return SkillEvaluationRecord(
            eval_id=str(row["eval_id"]),
            tier=int(row["tier"]),
            source=str(row["source"]),
            skill_id=str(row["skill_id"]),
            skill_revision=str(row["skill_revision"]),
            peer_skill_id=str(row["peer_skill_id"]),
            peer_skill_revision=str(row["peer_skill_revision"]),
            runtime=str(row["runtime"]),
            model=str(row["model"]),
            effort=str(row["effort"]),
            method=str(row["method"]),
            status=str(row["status"]),
            blocked_reason=str(row["blocked_reason"]),
            verdict=str(row["verdict"]),
            sample_size=int(row["sample_size"]),
            pass_delta_pp=float(row["pass_delta_pp"]) if row["pass_delta_pp"] is not None else None,
            median_elapsed_delta_ms=(
                float(row["median_elapsed_delta_ms"]) if row["median_elapsed_delta_ms"] is not None else None
            ),
            median_token_delta=(
                float(row["median_token_delta"]) if row["median_token_delta"] is not None else None
            ),
            disagreement_count=int(row["disagreement_count"]),
            expected_loads=int(row["expected_loads"]),
            missed_loads=int(row["missed_loads"]),
            unexpected_loads=int(row["unexpected_loads"]),
            explicit_loads=int(row["explicit_loads"]),
            deterministic_pass=None if det_raw is None else bool(int(det_raw)),
            rubric_verdict=str(row["rubric_verdict"]),
            metrics=self._parse_json(row["metrics_json"], {}),
            recorded_at=float(row["recorded_at"]),
        )

    def upsert_skill_observation(
        self,
        *,
        task_hash: str,
        attempt_id: str,
        source: str,
        runtime: str,
        role: str,
        model: str,
        session_hash: str,
        skill_id: str,
        evidence_kind: str,
        run_id: str = "",
        retry_round: int = 0,
        effort: str = "",
        parent_session_hash: str = "",
        skill_revision: str = "",
        skill_tier: str = "",
        measurement_status: str = "observed",
        read_count: int = 0,
        outcome: str = "unknown",
        elapsed_ms: int | None = None,
        tool_calls: int | None = None,
        input_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        output_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        recorded_at: float | None = None,
    ) -> SkillObservationRecord:
        self._require_writable()
        clean_task = sanitize_skill_field("task_hash", task_hash)
        clean_run = sanitize_skill_field("run_id", run_id)
        clean_attempt = sanitize_skill_field("attempt_id", attempt_id)
        clean_source = sanitize_skill_field("source", source)
        clean_runtime = sanitize_skill_field("runtime", runtime)
        clean_role = sanitize_skill_field("role", role)
        clean_model = sanitize_skill_field("model", model)
        clean_effort = sanitize_skill_field("effort", effort)
        clean_sess = sanitize_skill_field("session_hash", session_hash)
        clean_parent = sanitize_skill_field("parent_session_hash", parent_session_hash)
        clean_skill = sanitize_skill_field("skill_id", skill_id)
        clean_rev = sanitize_skill_field("skill_revision", skill_revision)
        clean_tier = sanitize_skill_field("skill_tier", skill_tier)
        clean_ev = sanitize_skill_field("evidence_kind", evidence_kind)
        clean_mstat = sanitize_skill_field("measurement_status", measurement_status)
        clean_out = sanitize_skill_field("outcome", outcome)
        ts = float(recorded_at if recorded_at is not None else time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO skill_observations (
                    task_hash, run_id, attempt_id, retry_round, source, runtime, role, model, effort,
                    session_hash, parent_session_hash, skill_id, skill_revision, skill_tier,
                    evidence_kind, measurement_status, read_count, outcome, elapsed_ms, tool_calls,
                    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
                    recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id, session_hash, skill_id, skill_revision, evidence_kind) DO UPDATE SET
                    task_hash = excluded.task_hash,
                    run_id = excluded.run_id,
                    retry_round = excluded.retry_round,
                    source = excluded.source,
                    runtime = excluded.runtime,
                    role = excluded.role,
                    model = excluded.model,
                    effort = excluded.effort,
                    parent_session_hash = excluded.parent_session_hash,
                    skill_tier = excluded.skill_tier,
                    measurement_status = excluded.measurement_status,
                    read_count = excluded.read_count,
                    outcome = excluded.outcome,
                    elapsed_ms = excluded.elapsed_ms,
                    tool_calls = excluded.tool_calls,
                    input_tokens = excluded.input_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens,
                    reasoning_tokens = excluded.reasoning_tokens,
                    recorded_at = excluded.recorded_at
                """,
                (
                    clean_task,
                    clean_run,
                    clean_attempt,
                    max(0, int(retry_round)),
                    clean_source,
                    clean_runtime,
                    clean_role,
                    clean_model,
                    clean_effort,
                    clean_sess,
                    clean_parent,
                    clean_skill,
                    clean_rev,
                    clean_tier,
                    clean_ev,
                    clean_mstat,
                    max(0, int(read_count)),
                    clean_out,
                    None if elapsed_ms is None else max(0, int(elapsed_ms)),
                    None if tool_calls is None else max(0, int(tool_calls)),
                    None if input_tokens is None else max(0, int(input_tokens)),
                    None if cache_read_tokens is None else max(0, int(cache_read_tokens)),
                    None if cache_write_tokens is None else max(0, int(cache_write_tokens)),
                    None if output_tokens is None else max(0, int(output_tokens)),
                    None if reasoning_tokens is None else max(0, int(reasoning_tokens)),
                    ts,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM skill_observations
                WHERE attempt_id = ? AND session_hash = ? AND skill_id = ?
                  AND skill_revision = ? AND evidence_kind = ?
                """,
                (clean_attempt, clean_sess, clean_skill, clean_rev, clean_ev),
            ).fetchone()
        assert row is not None
        return self._row_to_skill_observation(row)

    def upsert_skill_attempt_total(
        self,
        *,
        attempt_id: str,
        task_hash: str,
        source: str,
        runtime: str,
        role: str,
        model: str,
        run_id: str = "",
        retry_round: int = 0,
        effort: str = "",
        measurement_status: str = "observed",
        outcome: str = "unknown",
        elapsed_ms: int | None = None,
        tool_calls: int | None = None,
        input_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        output_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        recorded_at: float | None = None,
    ) -> SkillAttemptTotalRecord:
        self._require_writable()
        clean_attempt = sanitize_skill_field("attempt_id", attempt_id)
        clean_task = sanitize_skill_field("task_hash", task_hash)
        clean_run = sanitize_skill_field("run_id", run_id)
        clean_source = sanitize_skill_field("source", source)
        clean_runtime = sanitize_skill_field("runtime", runtime)
        clean_role = sanitize_skill_field("role", role)
        clean_model = sanitize_skill_field("model", model)
        clean_effort = sanitize_skill_field("effort", effort)
        clean_mstat = sanitize_skill_field("measurement_status", measurement_status)
        clean_out = sanitize_skill_field("outcome", outcome)
        ts = float(recorded_at if recorded_at is not None else time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO skill_attempt_totals (
                    attempt_id, task_hash, run_id, retry_round, source, runtime, role, model, effort,
                    measurement_status, outcome, elapsed_ms, tool_calls, input_tokens,
                    cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id) DO UPDATE SET
                    task_hash = excluded.task_hash,
                    run_id = excluded.run_id,
                    retry_round = excluded.retry_round,
                    source = excluded.source,
                    runtime = excluded.runtime,
                    role = excluded.role,
                    model = excluded.model,
                    effort = excluded.effort,
                    measurement_status = excluded.measurement_status,
                    outcome = excluded.outcome,
                    elapsed_ms = excluded.elapsed_ms,
                    tool_calls = excluded.tool_calls,
                    input_tokens = excluded.input_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    output_tokens = excluded.output_tokens,
                    reasoning_tokens = excluded.reasoning_tokens,
                    recorded_at = excluded.recorded_at
                """,
                (
                    clean_attempt,
                    clean_task,
                    clean_run,
                    max(0, int(retry_round)),
                    clean_source,
                    clean_runtime,
                    clean_role,
                    clean_model,
                    clean_effort,
                    clean_mstat,
                    clean_out,
                    None if elapsed_ms is None else max(0, int(elapsed_ms)),
                    None if tool_calls is None else max(0, int(tool_calls)),
                    None if input_tokens is None else max(0, int(input_tokens)),
                    None if cache_read_tokens is None else max(0, int(cache_read_tokens)),
                    None if cache_write_tokens is None else max(0, int(cache_write_tokens)),
                    None if output_tokens is None else max(0, int(output_tokens)),
                    None if reasoning_tokens is None else max(0, int(reasoning_tokens)),
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM skill_attempt_totals WHERE attempt_id = ?", (clean_attempt,)
            ).fetchone()
        assert row is not None
        return self._row_to_skill_attempt_total(row)

    def upsert_skill_evaluation(
        self,
        *,
        eval_id: str,
        tier: int,
        source: str,
        skill_id: str,
        runtime: str,
        model: str,
        status: str,
        skill_revision: str = "",
        peer_skill_id: str = "",
        peer_skill_revision: str = "",
        effort: str = "",
        method: str = "",
        blocked_reason: str = "",
        verdict: str = "",
        sample_size: int = 0,
        pass_delta_pp: float | None = None,
        median_elapsed_delta_ms: float | None = None,
        median_token_delta: float | None = None,
        disagreement_count: int = 0,
        expected_loads: int = 0,
        missed_loads: int = 0,
        unexpected_loads: int = 0,
        explicit_loads: int = 0,
        deterministic_pass: bool | None = None,
        rubric_verdict: str = "",
        metrics: Mapping[str, Any] | None = None,
        recorded_at: float | None = None,
    ) -> SkillEvaluationRecord:
        self._require_writable()
        clean_eval_id = sanitize_skill_field("eval_id", eval_id)
        clean_source = sanitize_skill_field("source", source)
        if clean_source not in {"eval", "fixture"}:
            raise ValueError(f"Evaluation source must be 'eval' or 'fixture', got {clean_source!r}")
        clean_skill = sanitize_skill_field("skill_id", skill_id)
        clean_rev = sanitize_skill_field("skill_revision", skill_revision)
        clean_peer = sanitize_skill_field("peer_skill_id", peer_skill_id)
        clean_peer_rev = sanitize_skill_field("peer_skill_revision", peer_skill_revision)
        clean_runtime = sanitize_skill_field("runtime", runtime)
        clean_model = sanitize_skill_field("model", model)
        clean_effort = sanitize_skill_field("effort", effort)
        clean_method = sanitize_skill_field("method", method)
        clean_status = sanitize_skill_field("status", status)
        clean_blocked = sanitize_skill_field("blocked_reason", blocked_reason)
        clean_verdict = sanitize_skill_field("verdict", verdict)
        clean_rubric = sanitize_skill_field("rubric_verdict", rubric_verdict)
        clean_metrics = sanitize_skill_metrics(metrics)
        ts = float(recorded_at if recorded_at is not None else time.time())
        det_int = None if deterministic_pass is None else (1 if deterministic_pass else 0)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO skill_evaluations (
                    eval_id, tier, source, skill_id, skill_revision, peer_skill_id, peer_skill_revision,
                    runtime, model, effort, method, status, blocked_reason, verdict, sample_size,
                    pass_delta_pp, median_elapsed_delta_ms, median_token_delta, disagreement_count,
                    expected_loads, missed_loads, unexpected_loads, explicit_loads,
                    deterministic_pass, rubric_verdict, metrics_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(eval_id) DO UPDATE SET
                    tier = excluded.tier,
                    source = excluded.source,
                    skill_id = excluded.skill_id,
                    skill_revision = excluded.skill_revision,
                    peer_skill_id = excluded.peer_skill_id,
                    peer_skill_revision = excluded.peer_skill_revision,
                    runtime = excluded.runtime,
                    model = excluded.model,
                    effort = excluded.effort,
                    method = excluded.method,
                    status = excluded.status,
                    blocked_reason = excluded.blocked_reason,
                    verdict = excluded.verdict,
                    sample_size = excluded.sample_size,
                    pass_delta_pp = excluded.pass_delta_pp,
                    median_elapsed_delta_ms = excluded.median_elapsed_delta_ms,
                    median_token_delta = excluded.median_token_delta,
                    disagreement_count = excluded.disagreement_count,
                    expected_loads = excluded.expected_loads,
                    missed_loads = excluded.missed_loads,
                    unexpected_loads = excluded.unexpected_loads,
                    explicit_loads = excluded.explicit_loads,
                    deterministic_pass = excluded.deterministic_pass,
                    rubric_verdict = excluded.rubric_verdict,
                    metrics_json = excluded.metrics_json,
                    recorded_at = excluded.recorded_at
                """,
                (
                    clean_eval_id,
                    int(tier),
                    clean_source,
                    clean_skill,
                    clean_rev,
                    clean_peer,
                    clean_peer_rev,
                    clean_runtime,
                    clean_model,
                    clean_effort,
                    clean_method,
                    clean_status,
                    clean_blocked,
                    clean_verdict,
                    max(0, int(sample_size)),
                    pass_delta_pp,
                    median_elapsed_delta_ms,
                    median_token_delta,
                    max(0, int(disagreement_count)),
                    max(0, int(expected_loads)),
                    max(0, int(missed_loads)),
                    max(0, int(unexpected_loads)),
                    max(0, int(explicit_loads)),
                    det_int,
                    clean_rubric,
                    json.dumps(clean_metrics, sort_keys=True),
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM skill_evaluations WHERE eval_id = ?", (clean_eval_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_skill_evaluation(row)

    def list_skill_observations(
        self,
        *,
        since: float | None = None,
        skill_id: str | None = None,
        skill_revision: str | None = None,
        runtime: str | None = None,
        model: str | None = None,
        role: str | None = None,
        source: str | None = None,
    ) -> list[SkillObservationRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("recorded_at >= ?")
            params.append(float(since))
        if skill_id is not None:
            clauses.append("skill_id = ?")
            params.append(skill_id)
        if skill_revision is not None:
            clauses.append("skill_revision = ?")
            params.append(skill_revision)
        if runtime is not None:
            clauses.append("runtime = ?")
            params.append(runtime)
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if source is not None and source != "all":
            clauses.append("source = ?")
            params.append(source)
        sql = "SELECT * FROM skill_observations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_at ASC, id ASC"
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (FileNotFoundError, sqlite3.OperationalError):
            if self.read_only:
                return []
            raise
        return [self._row_to_skill_observation(r) for r in rows]

    def list_skill_attempt_totals(
        self,
        *,
        since: float | None = None,
        runtime: str | None = None,
        model: str | None = None,
        role: str | None = None,
        source: str | None = None,
    ) -> list[SkillAttemptTotalRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("recorded_at >= ?")
            params.append(float(since))
        if runtime is not None:
            clauses.append("runtime = ?")
            params.append(runtime)
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if source is not None and source != "all":
            clauses.append("source = ?")
            params.append(source)
        sql = "SELECT * FROM skill_attempt_totals"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_at ASC, attempt_id ASC"
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (FileNotFoundError, sqlite3.OperationalError):
            if self.read_only:
                return []
            raise
        return [self._row_to_skill_attempt_total(r) for r in rows]

    def list_skill_evaluations(
        self,
        *,
        since: float | None = None,
        skill_id: str | None = None,
        skill_revision: str | None = None,
        runtime: str | None = None,
        model: str | None = None,
        source: str | None = None,
        tier: int | None = None,
    ) -> list[SkillEvaluationRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("recorded_at >= ?")
            params.append(float(since))
        if skill_id is not None:
            clauses.append("skill_id = ?")
            params.append(skill_id)
        if skill_revision is not None:
            clauses.append("skill_revision = ?")
            params.append(skill_revision)
        if runtime is not None:
            clauses.append("runtime = ?")
            params.append(runtime)
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        if source is not None and source != "all":
            clauses.append("source = ?")
            params.append(source)
        if tier is not None:
            clauses.append("tier = ?")
            params.append(int(tier))
        sql = "SELECT * FROM skill_evaluations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_at ASC, eval_id ASC"
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (FileNotFoundError, sqlite3.OperationalError):
            if self.read_only:
                return []
            raise
        return [self._row_to_skill_evaluation(r) for r in rows]

    def purge_skill_data(
        self,
        *,
        older_than_ts: float | None = None,
        skill_id: str | None = None,
        source: str | None = None,
        purge_all: bool = False,
    ) -> dict[str, int]:
        self._require_writable()
        if not purge_all and older_than_ts is None and skill_id is None and source is None:
            raise ValueError("Specify purge_all=True or at least one filter (older_than_ts, skill_id, source)")
        counts = {"skill_observations": 0, "skill_attempt_totals": 0, "skill_evaluations": 0}
        with self._connect() as conn:
            if purge_all:
                for table_name in counts:
                    cur = conn.execute(f"DELETE FROM {table_name}")
                    counts[table_name] = int(cur.rowcount or 0)
                return counts

            for table_name, has_skill in (
                ("skill_observations", True),
                ("skill_evaluations", True),
                ("skill_attempt_totals", False),
            ):
                if skill_id is not None and not has_skill:
                    continue
                clauses: list[str] = []
                params: list[Any] = []
                if older_than_ts is not None:
                    clauses.append("recorded_at < ?")
                    params.append(float(older_than_ts))
                if skill_id is not None and has_skill:
                    clauses.append("skill_id = ?")
                    params.append(skill_id)
                if source is not None and source != "all":
                    clauses.append("source = ?")
                    params.append(source)
                if not clauses:
                    continue
                cur = conn.execute(f"DELETE FROM {table_name} WHERE " + " AND ".join(clauses), params)
                counts[table_name] = int(cur.rowcount or 0)
        return counts

    @staticmethod
    def _parse_alert_bead_ref(body: str | None, *, title: str | None = None) -> tuple[str, str]:
        bead_ids, repo = extract_alert_bead_refs(body, title=title)
        return (bead_ids[0] if bead_ids else "", repo)

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> AlertRecord:
        keys = set(row.keys())
        return AlertRecord(
            alert_id=str(row["alert_id"]),
            lane_id=row["lane_id"],
            source=str(row["source"]),
            title=str(row["title"]),
            body=row["body"],
            sound=row["sound"],
            status=str(row["status"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            resolved_by=row["resolved_by"],
            machine=str(row["machine"] or "") if "machine" in keys else "",
            issue_id=str(row["issue_id"] or "") if "issue_id" in keys else "",
            repo=str(row["repo"] or "") if "repo" in keys else "",
            repo_path=str(row["repo_path"] or "") if "repo_path" in keys else "",
            dedupe_key=str(row["dedupe_key"] or "") if "dedupe_key" in keys else "",
        )

    def open_alert(
        self,
        title: str,
        *,
        body: str | None = None,
        lane_id: str | None = None,
        source: str = "notify",
        sound: str | None = None,
        issue_id: str = "",
        repo: str = "",
        repo_path: str = "",
        machine: str = "",
        dedupe_key: str = "",
        now: float | None = None,
    ) -> tuple[AlertRecord, bool]:
        """Open or deduplicate an open human-attention alert."""
        ts = time.time() if now is None else float(now)
        parsed_issue, parsed_repo = self._parse_alert_bead_ref(body, title=title)
        eff_issue = (issue_id or parsed_issue).strip()
        eff_repo = (repo or parsed_repo).strip()
        eff_repo_path = (repo_path or "").strip()
        eff_machine = (machine or "").strip()
        eff_dedupe = (dedupe_key or "").strip()
        with self._connect() as conn:
            dedupe_first_sources = (
                "wiki_queue_failed",
                "git_freshness_fallback",
                "dispatcher_dead_letter",
                "dispatcher_human_decision",
                "repo_init_blocked",
            )
            if source in dedupe_first_sources and eff_dedupe:
                existing = conn.execute(
                    "SELECT * FROM alerts WHERE status = 'open' AND dedupe_key = ? ORDER BY created_at ASC, alert_id ASC LIMIT 1",
                    (eff_dedupe,),
                ).fetchone()
            elif lane_id is not None and source not in dedupe_first_sources:
                existing = conn.execute(
                    "SELECT * FROM alerts WHERE status = 'open' AND lane_id = ? AND source NOT IN ('wiki_queue_failed', 'git_freshness_fallback', 'dispatcher_dead_letter', 'dispatcher_human_decision', 'repo_init_blocked') ORDER BY created_at ASC, alert_id ASC LIMIT 1",
                    (lane_id,),
                ).fetchone()
            elif eff_dedupe:
                existing = conn.execute(
                    "SELECT * FROM alerts WHERE status = 'open' AND dedupe_key = ? ORDER BY created_at ASC, alert_id ASC LIMIT 1",
                    (eff_dedupe,),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT * FROM alerts WHERE status = 'open' AND lane_id IS NULL AND title = ? ORDER BY created_at ASC, alert_id ASC LIMIT 1",
                    (title,),
                ).fetchone()
            if existing is not None:
                next_body = body if body is not None else existing["body"]
                next_sound = sound if sound is not None else existing["sound"]
                next_issue = eff_issue or str(existing["issue_id"] or "")
                next_repo = eff_repo or str(existing["repo"] or "")
                next_repo_path = eff_repo_path or str(existing["repo_path"] or "")
                next_machine = eff_machine or str(existing["machine"] or "")
                next_dedupe = eff_dedupe or str(existing["dedupe_key"] or "")
                conn.execute(
                    """
                    UPDATE alerts
                    SET title = ?, body = ?, sound = ?, source = ?,
                        issue_id = ?, repo = ?, repo_path = ?, machine = ?, dedupe_key = ?,
                        updated_at = ?
                    WHERE alert_id = ?
                    """,
                    (
                        title,
                        next_body,
                        next_sound,
                        source,
                        next_issue,
                        next_repo,
                        next_repo_path,
                        next_machine,
                        next_dedupe,
                        ts,
                        existing["alert_id"],
                    ),
                )
                row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (existing["alert_id"],)).fetchone()
                assert row is not None
                return (self._row_to_alert(row), False)

            alert_id = f"alert-{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, lane_id, source, title, body, sound,
                    issue_id, repo, repo_path, machine, dedupe_key,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    alert_id,
                    lane_id,
                    source,
                    title,
                    body,
                    sound,
                    eff_issue,
                    eff_repo,
                    eff_repo_path,
                    eff_machine,
                    eff_dedupe,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    lane_id,
                    "human_alert_opened",
                    json.dumps(
                        {
                            "alert_id": alert_id,
                            "source": source,
                            "title": title,
                            "sound": sound,
                            "issue_id": eff_issue,
                            "repo": eff_repo,
                            "dedupe_key": eff_dedupe,
                        },
                        sort_keys=True,
                    ),
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
            assert row is not None
            return (self._row_to_alert(row), True)

    def list_alerts(
        self,
        *,
        open_only: bool = True,
        lane_id: str | None = None,
    ) -> list[AlertRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if open_only:
            clauses.append("status = 'open'")
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM alerts {where} ORDER BY created_at ASC, alert_id ASC",
                params,
            ).fetchall()
        return [self._row_to_alert(row) for row in rows]

    def resolve_alerts(
        self,
        *,
        alert_id: str | None = None,
        lane_id: str | None = None,
        issue_id: str | None = None,
        dedupe_key: str | None = None,
        repo: str | None = None,
        source: str | None = None,
        exclude_sources: Sequence[str] | None = None,
        hq_only: bool = False,
        all_open: bool = False,
        resolved_by: str = "manual",
        created_before: float | None = None,
        now: float | None = None,
    ) -> int:
        if alert_id is None and lane_id is None and issue_id is None and dedupe_key is None and not hq_only and not all_open:
            raise ValueError("resolve_alerts requires at least one selector")
        clauses: list[str] = ["status = 'open'"]
        params: list[Any] = []
        if alert_id is not None:
            clauses.append("alert_id = ?")
            params.append(alert_id)
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if issue_id is not None:
            clauses.append("issue_id = ?")
            params.append(issue_id)
        if dedupe_key is not None:
            clauses.append("dedupe_key = ?")
            params.append(dedupe_key)
        if repo is not None:
            clauses.append("(repo = '' OR repo = ?)")
            params.append(repo)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if exclude_sources:
            excluded = [str(s) for s in exclude_sources if str(s)]
            if excluded:
                placeholders = ", ".join("?" for _ in excluded)
                clauses.append(f"source NOT IN ({placeholders})")
                params.extend(excluded)
        if hq_only:
            clauses.append("lane_id IS NULL")
        if created_before is not None:
            clauses.append("created_at <= ?")
            params.append(float(created_before))
        where = " AND ".join(clauses)
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT alert_id, lane_id, title FROM alerts WHERE {where}",
                params,
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                f"""
                UPDATE alerts
                SET status = 'resolved', updated_at = ?, resolved_at = ?, resolved_by = ?
                WHERE {where}
                """,
                [ts, ts, resolved_by, *params],
            )
            for row in rows:
                conn.execute(
                    "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    (
                        row["lane_id"],
                        "human_alert_resolved",
                        json.dumps(
                            {
                                "alert_id": row["alert_id"],
                                "resolved_by": resolved_by,
                                "title": row["title"],
                            },
                            sort_keys=True,
                        ),
                        ts,
                    ),
                )
        return len(rows)

    @staticmethod
    def _row_to_permission_request(row: sqlite3.Row) -> PermissionRequestRecord:
        return PermissionRequestRecord(
            request_id=str(row["request_id"]),
            machine=str(row["machine"] or ""),
            workspace_id=str(row["workspace_id"] or ""),
            space_name=str(row["space_name"] or ""),
            lane_id=str(row["lane_id"] or ""),
            repo_name=str(row["repo_name"] or ""),
            stage=str(row["stage"] or ""),
            role=str(row["role"] or ""),
            pane_id=str(row["pane_id"] or ""),
            agent_name=str(row["agent_name"] or ""),
            prompt_kind=str(row["prompt_kind"] or "permission"),
            tool_kind=str(row["tool_kind"] or "unknown"),
            requested_action=str(row["requested_action"] or ""),
            normalized_pattern=str(row["normalized_pattern"] or ""),
            suggested_rule=str(row["suggested_rule"] or ""),
            bypass_sandbox=bool(row["bypass_sandbox"]),
            excerpt=str(row["excerpt"] or ""),
            status=str(row["status"] or "open"),
            outcome=str(row["outcome"] or "open"),
            requested_at=float(row["requested_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            wait_seconds=float(row["wait_seconds"]) if row["wait_seconds"] is not None else None,
        )

    def open_permission_request(
        self,
        *,
        role: str,
        pane_id: str,
        agent_name: str = "",
        lane_id: str = "",
        repo_name: str = "",
        stage: str = "",
        workspace_id: str = "",
        space_name: str = "",
        machine: str = "",
        prompt_kind: str = "permission",
        tool_kind: str = "other",
        requested_action: str = "",
        normalized_pattern: str = "",
        suggested_rule: str = "",
        bypass_sandbox: bool = False,
        excerpt: str = "",
        now: float | None = None,
    ) -> tuple[PermissionRequestRecord, bool]:
        """Record an active interactive permission prompt, deduping while open on the same pane."""
        self._require_writable()
        ts = time.time() if now is None else float(now)
        pane_key = str(pane_id or "").strip()
        pat_key = str(normalized_pattern or "").strip()
        act_key = str(requested_action or "").strip()
        with self._connect() as conn:
            existing: sqlite3.Row | None = None
            if pane_key:
                existing = conn.execute(
                    """
                    SELECT * FROM permission_requests
                    WHERE status = 'open' AND pane_id = ?
                    ORDER BY requested_at DESC LIMIT 1
                    """,
                    (pane_key,),
                ).fetchone()
            elif lane_id and role:
                existing = conn.execute(
                    """
                    SELECT * FROM permission_requests
                    WHERE status = 'open' AND lane_id = ? AND role = ?
                    ORDER BY requested_at DESC LIMIT 1
                    """,
                    (str(lane_id), str(role)),
                ).fetchone()

            if existing is not None:
                from .permissions_stats import _VALID_GIT_SUBCOMMANDS

                def _is_weak_pattern(pat: str) -> bool:
                    p = pat.strip().lower()
                    if not p or p in ("command(unknown)", "other(unknown)"):
                        return True
                    if p.startswith("command(git ") and p.endswith(")"):
                        sub = p[len("command(git ") : -1].strip().split()[0]
                        if sub not in _VALID_GIT_SUBCOMMANDS:
                            return True
                    return False

                ex_pat = str(existing["normalized_pattern"] or "")
                ex_act = str(existing["requested_action"] or "")
                ex_compact = re.sub(r"\s+", "", ex_act.strip("….")).lower()
                new_compact = re.sub(r"\s+", "", act_key.strip("….")).lower()
                weak_either = _is_weak_pattern(ex_pat) or _is_weak_pattern(pat_key)
                patterns_compatible = (ex_pat == pat_key) or weak_either
                min_compact = 8 if weak_either else 12
                aligned_substring = (
                    ex_compact.startswith(new_compact)
                    or ex_compact.endswith(new_compact)
                    or new_compact.startswith(ex_compact)
                    or new_compact.endswith(ex_compact)
                )
                rewrap_match = (
                    patterns_compatible
                    and len(ex_compact) >= min_compact
                    and len(new_compact) >= min_compact
                    and aligned_substring
                )
                same_prompt = (
                    (pat_key and ex_pat == pat_key and (not ex_compact or not new_compact or aligned_substring))
                    or (act_key and ex_act == act_key)
                    or rewrap_match
                    or (not pat_key and not act_key)
                )
                if same_prompt:
                    prefer_new_action = (
                        (not ex_act and bool(act_key))
                        or (
                            len(new_compact) > len(ex_compact)
                            and not _is_weak_pattern(pat_key)
                        )
                    )
                    next_act = act_key[:240] if prefer_new_action else ex_act
                    next_pat = pat_key[:160] if (prefer_new_action or not ex_pat) and pat_key else ex_pat
                    next_excerpt = str(excerpt or "")[:240] if (prefer_new_action or not str(existing["excerpt"] or "")) and excerpt else str(existing["excerpt"] or "")
                    next_suggested = (
                        str(suggested_rule or "")[:160]
                        if prefer_new_action
                        else (str(existing["suggested_rule"] or "") or str(suggested_rule or "")[:160])
                    )
                    # Enrich any previously missing or truncated fields without resetting requested_at.
                    conn.execute(
                        """
                        UPDATE permission_requests
                        SET workspace_id = CASE WHEN workspace_id = '' THEN ? ELSE workspace_id END,
                            space_name = CASE WHEN space_name = '' THEN ? ELSE space_name END,
                            excerpt = ?,
                            requested_action = ?,
                            normalized_pattern = ?,
                            suggested_rule = ?
                        WHERE request_id = ?
                        """,
                        (
                            str(workspace_id or ""),
                            str(space_name or ""),
                            next_excerpt,
                            next_act,
                            next_pat,
                            next_suggested,
                            str(existing["request_id"]),
                        ),
                    )
                    refreshed = conn.execute(
                        "SELECT * FROM permission_requests WHERE request_id = ?",
                        (str(existing["request_id"]),),
                    ).fetchone()
                    return self._row_to_permission_request(refreshed or existing), False
                # Different prompt on the same pane means previous prompt was resolved before this one appeared.
                prev_wait = max(0.0, ts - float(existing["requested_at"]))
                conn.execute(
                    """
                    UPDATE permission_requests
                    SET status = 'resolved', outcome = 'approved', resolved_at = ?, wait_seconds = ?
                    WHERE request_id = ?
                    """,
                    (ts, prev_wait, str(existing["request_id"])),
                )

            req_id = f"perm-{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO permission_requests (
                    request_id, machine, workspace_id, space_name, lane_id, repo_name, stage, role,
                    pane_id, agent_name, prompt_kind, tool_kind, requested_action, normalized_pattern,
                    suggested_rule, bypass_sandbox, excerpt, status, outcome, requested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 'open', ?)
                """,
                (
                    req_id,
                    str(machine or ""),
                    str(workspace_id or ""),
                    str(space_name or ""),
                    str(lane_id or ""),
                    str(repo_name or ""),
                    str(stage or ""),
                    str(role or ""),
                    pane_key,
                    str(agent_name or ""),
                    str(prompt_kind or "permission"),
                    str(tool_kind or "other"),
                    act_key[:240],
                    pat_key[:160],
                    str(suggested_rule or "")[:160],
                    1 if bypass_sandbox else 0,
                    str(excerpt or "")[:240],
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    lane_id or None,
                    "permission_requested",
                    json.dumps(
                        {
                            "request_id": req_id,
                            "role": role,
                            "pane_id": pane_key,
                            "repo_name": repo_name,
                            "stage": stage,
                            "tool_kind": tool_kind,
                            "normalized_pattern": pat_key,
                            "excerpt": str(excerpt or "")[:160],
                        },
                        sort_keys=True,
                    ),
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM permission_requests WHERE request_id = ?",
                (req_id,),
            ).fetchone()
        return self._row_to_permission_request(row), True

    def resolve_permission_requests(
        self,
        *,
        request_id: str | None = None,
        pane_id: str | None = None,
        lane_id: str | None = None,
        role: str | None = None,
        outcome: str = "approved",
        now: float | None = None,
    ) -> list[PermissionRequestRecord]:
        """Resolve open permission requests and compute wait duration."""
        self._require_writable()
        if request_id is None and pane_id is None and lane_id is None and role is None:
            raise ValueError("resolve_permission_requests requires at least one selector")
        clauses: list[str] = ["status = 'open'"]
        params: list[Any] = []
        if request_id is not None:
            clauses.append("request_id = ?")
            params.append(request_id)
        if pane_id is not None:
            clauses.append("pane_id = ?")
            params.append(pane_id)
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        where = " AND ".join(clauses)
        ts = time.time() if now is None else float(now)
        norm_outcome = str(outcome or "unknown").strip().lower() or "unknown"
        resolved: list[PermissionRequestRecord] = []
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM permission_requests WHERE {where}", params).fetchall()
            if not rows:
                return []
            for row in rows:
                wait_s = round(max(0.0, ts - float(row["requested_at"])), 2)
                conn.execute(
                    """
                    UPDATE permission_requests
                    SET status = 'resolved', outcome = ?, resolved_at = ?, wait_seconds = ?
                    WHERE request_id = ?
                    """,
                    (norm_outcome, ts, wait_s, str(row["request_id"])),
                )
                conn.execute(
                    "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    (
                        str(row["lane_id"]) or None,
                        "permission_resolved",
                        json.dumps(
                            {
                                "request_id": str(row["request_id"]),
                                "role": str(row["role"] or ""),
                                "pane_id": str(row["pane_id"] or ""),
                                "normalized_pattern": str(row["normalized_pattern"] or ""),
                                "outcome": norm_outcome,
                                "wait_seconds": wait_s,
                            },
                            sort_keys=True,
                        ),
                        ts,
                    ),
                )
                updated = conn.execute(
                    "SELECT * FROM permission_requests WHERE request_id = ?",
                    (str(row["request_id"]),),
                ).fetchone()
                if updated is not None:
                    resolved.append(self._row_to_permission_request(updated))
        return resolved

    def list_permission_requests(
        self,
        *,
        open_only: bool = False,
        since: float | None = None,
        repo_name: str | None = None,
        role: str | None = None,
        lane_id: str | None = None,
        limit: int | None = None,
    ) -> list[PermissionRequestRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if open_only:
            clauses.append("status = 'open'")
        if since is not None:
            clauses.append("requested_at >= ?")
            params.append(float(since))
        if repo_name is not None:
            clauses.append("repo_name = ?")
            params.append(repo_name)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if lane_id is not None:
            clauses.append("lane_id = ?")
            params.append(lane_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim_sql = f" LIMIT {max(1, int(limit))}" if limit is not None else ""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM permission_requests {where} ORDER BY requested_at DESC, request_id DESC{lim_sql}",
                    params,
                ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [self._row_to_permission_request(row) for row in rows]

    def _row_to_portfolio_sync_run(self, row: sqlite3.Row) -> PortfolioSyncRun:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}
        return PortfolioSyncRun(
            run_id=str(row["run_id"]),
            started_at=float(row["started_at"]),
            completed_at=float(row["completed_at"]) if row["completed_at"] is not None else None,
            dry_run=bool(row["dry_run"]),
            collector_verdict=str(row["collector_verdict"] or ""),
            gate_action=str(row["gate_action"] or ""),
            gate_active=bool(row["gate_active"]),
            outcome=str(row["outcome"] or ""),
            bead_id=str(row["bead_id"] or ""),
            pr_url=str(row["pr_url"] or ""),
            digest_path=str(row["digest_path"] or ""),
            error=str(row["error"] or ""),
            meta=meta,
        )

    def record_portfolio_sync_run(
        self,
        run_id: str,
        *,
        started_at: float,
        completed_at: float | None = None,
        dry_run: bool = False,
        collector_verdict: str = "",
        gate_action: str = "",
        gate_active: bool = False,
        outcome: str = "",
        bead_id: str = "",
        pr_url: str = "",
        digest_path: str = "",
        error: str = "",
        meta: dict[str, Any] | None = None,
    ) -> PortfolioSyncRun:
        now = time.time() if completed_at is None else float(completed_at)
        meta_json = json.dumps(meta or {}, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO portfolio_sync_runs (
                    run_id, started_at, completed_at, dry_run,
                    collector_verdict, gate_action, gate_active, outcome,
                    bead_id, pr_url, digest_path, error, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    completed_at = excluded.completed_at,
                    dry_run = excluded.dry_run,
                    collector_verdict = excluded.collector_verdict,
                    gate_action = excluded.gate_action,
                    gate_active = excluded.gate_active,
                    outcome = excluded.outcome,
                    bead_id = excluded.bead_id,
                    pr_url = excluded.pr_url,
                    digest_path = excluded.digest_path,
                    error = excluded.error,
                    meta_json = excluded.meta_json
                """,
                (
                    run_id,
                    float(started_at),
                    now,
                    1 if dry_run else 0,
                    collector_verdict,
                    gate_action,
                    1 if gate_active else 0,
                    outcome,
                    bead_id,
                    pr_url,
                    digest_path,
                    error,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM portfolio_sync_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_portfolio_sync_run(row)

    def list_portfolio_sync_runs(self, *, limit: int = 20) -> list[PortfolioSyncRun]:
        lim = max(1, int(limit))
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM portfolio_sync_runs ORDER BY started_at DESC, run_id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [self._row_to_portfolio_sync_run(row) for row in rows]

    def latest_portfolio_sync_run(self) -> PortfolioSyncRun | None:
        items = self.list_portfolio_sync_runs(limit=1)
        return items[0] if items else None

    def _row_to_provider_health(self, row: sqlite3.Row) -> ProviderHealthRecord:
        return ProviderHealthRecord(
            provider_key=str(row["provider_key"]),
            consecutive_failures=int(row["consecutive_failures"]),
            open_until=float(row["open_until"]),
            last_error=str(row["last_error"] or ""),
            last_ok_at=float(row["last_ok_at"]) if row["last_ok_at"] is not None else None,
            updated_at=float(row["updated_at"]),
        )

    def get_provider_health(self, provider_key: str) -> ProviderHealthRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM llm_provider_health WHERE provider_key = ?",
                (provider_key,),
            ).fetchone()
        return self._row_to_provider_health(row) if row is not None else None

    def list_provider_health(self) -> list[ProviderHealthRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_provider_health ORDER BY provider_key ASC",
            ).fetchall()
        return [self._row_to_provider_health(r) for r in rows]

    def record_provider_success(self, provider_key: str, *, now: float | None = None) -> ProviderHealthRecord:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO llm_provider_health (
                    provider_key, consecutive_failures, open_until, last_error, last_ok_at, updated_at
                ) VALUES (?, 0, 0, '', ?, ?)
                ON CONFLICT(provider_key) DO UPDATE SET
                    consecutive_failures = 0,
                    open_until = 0,
                    last_error = '',
                    last_ok_at = excluded.last_ok_at,
                    updated_at = excluded.updated_at
                """,
                (provider_key, ts, ts),
            )
            row = conn.execute(
                "SELECT * FROM llm_provider_health WHERE provider_key = ?",
                (provider_key,),
            ).fetchone()
        assert row is not None
        return self._row_to_provider_health(row)

    def record_provider_failure(
        self,
        provider_key: str,
        error: str,
        *,
        failure_threshold: int = 3,
        cooldown_s: float = 600.0,
        now: float | None = None,
    ) -> ProviderHealthRecord:
        ts = time.time() if now is None else float(now)
        thresh = max(1, int(failure_threshold))
        err_clean = str(error or "")[:300]
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT consecutive_failures, last_ok_at FROM llm_provider_health WHERE provider_key = ?",
                (provider_key,),
            ).fetchone()
            failures = (int(existing["consecutive_failures"]) + 1) if existing is not None else 1
            last_ok = existing["last_ok_at"] if existing is not None else None
            open_until = (ts + max(1.0, float(cooldown_s))) if failures >= thresh else 0.0
            conn.execute(
                """
                INSERT INTO llm_provider_health (
                    provider_key, consecutive_failures, open_until, last_error, last_ok_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_key) DO UPDATE SET
                    consecutive_failures = excluded.consecutive_failures,
                    open_until = excluded.open_until,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (provider_key, failures, open_until, err_clean, last_ok, ts),
            )
            row = conn.execute(
                "SELECT * FROM llm_provider_health WHERE provider_key = ?",
                (provider_key,),
            ).fetchone()
        assert row is not None
        return self._row_to_provider_health(row)

    def _row_to_kube_watch_item(self, row: sqlite3.Row) -> KubeWatchItem:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}
        return KubeWatchItem(
            fingerprint=str(row["fingerprint"]),
            source_type=str(row["source_type"]),
            cluster=str(row["cluster"] or ""),
            repo_name=str(row["repo_name"] or ""),
            repo_root=str(row["repo_root"] or ""),
            title=str(row["title"] or ""),
            severity=str(row["severity"] or "warning"),
            bead_id=str(row["bead_id"] or ""),
            pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
            head_sha=str(row["head_sha"] or ""),
            triage_action=str(row["triage_action"] or "propose"),
            status=str(row["status"] or "open"),
            first_seen_at=float(row["first_seen_at"]),
            last_seen_at=float(row["last_seen_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            meta=meta,
        )

    def get_kube_watch_item(self, fingerprint: str) -> KubeWatchItem | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM kube_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_kube_watch_item(row) if row is not None else None

    def get_kube_watch_items_by_bead(self, bead_id: str, *, status: str | None = None) -> list[KubeWatchItem]:
        clauses = ["bead_id = ?"]
        params: list[Any] = [bead_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM kube_watch_items WHERE {where} ORDER BY last_seen_at DESC",
                tuple(params),
            ).fetchall()
        return [self._row_to_kube_watch_item(row) for row in rows]

    def upsert_kube_watch_item(
        self,
        *,
        fingerprint: str,
        source_type: str,
        cluster: str = "",
        repo_name: str = "",
        repo_root: str = "",
        title: str = "",
        severity: str = "warning",
        bead_id: str = "",
        pr_number: int | None = None,
        head_sha: str = "",
        triage_action: str = "propose",
        status: str = "open",
        meta: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> KubeWatchItem:
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(meta or {}), sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kube_watch_items (
                    fingerprint, source_type, cluster, repo_name, repo_root, title,
                    severity, bead_id, pr_number, head_sha, triage_action, status,
                    first_seen_at, last_seen_at, resolved_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    source_type = excluded.source_type,
                    cluster = excluded.cluster,
                    repo_name = excluded.repo_name,
                    repo_root = excluded.repo_root,
                    title = excluded.title,
                    severity = excluded.severity,
                    bead_id = CASE WHEN excluded.bead_id != '' THEN excluded.bead_id ELSE kube_watch_items.bead_id END,
                    pr_number = COALESCE(excluded.pr_number, kube_watch_items.pr_number),
                    head_sha = CASE WHEN excluded.head_sha != '' THEN excluded.head_sha ELSE kube_watch_items.head_sha END,
                    triage_action = excluded.triage_action,
                    status = excluded.status,
                    last_seen_at = excluded.last_seen_at,
                    resolved_at = CASE WHEN excluded.status = 'open' THEN NULL ELSE kube_watch_items.resolved_at END,
                    meta_json = excluded.meta_json
                """,
                (
                    fingerprint,
                    source_type,
                    cluster,
                    repo_name,
                    repo_root,
                    title,
                    severity,
                    bead_id,
                    pr_number,
                    head_sha,
                    triage_action,
                    status,
                    ts,
                    ts,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM kube_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        assert row is not None
        return self._row_to_kube_watch_item(row)

    def mark_kube_watch_resolved(
        self,
        fingerprint: str,
        *,
        now: float | None = None,
        meta_update: Mapping[str, Any] | None = None,
    ) -> KubeWatchItem | None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            if meta_update:
                existing = conn.execute(
                    "SELECT meta_json FROM kube_watch_items WHERE fingerprint = ? AND status != 'resolved'",
                    (fingerprint,),
                ).fetchone()
                if existing is None:
                    return None
                try:
                    merged_meta = json.loads(existing["meta_json"] or "{}")
                    if not isinstance(merged_meta, dict):
                        merged_meta = {}
                except (TypeError, ValueError):
                    merged_meta = {}
                merged_meta.update(dict(meta_update))
                meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
                cur = conn.execute(
                    """
                    UPDATE kube_watch_items
                    SET status = 'resolved', resolved_at = ?, last_seen_at = ?, meta_json = ?
                    WHERE fingerprint = ? AND status != 'resolved'
                    """,
                    (ts, ts, meta_json, fingerprint),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE kube_watch_items
                    SET status = 'resolved', resolved_at = ?, last_seen_at = ?
                    WHERE fingerprint = ? AND status != 'resolved'
                    """,
                    (ts, ts, fingerprint),
                )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM kube_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_kube_watch_item(row) if row is not None else None

    def update_kube_watch_item_meta(
        self,
        fingerprint: str,
        meta_update: Mapping[str, Any],
    ) -> KubeWatchItem | None:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT meta_json FROM kube_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if existing is None:
                return None
            try:
                merged_meta = json.loads(existing["meta_json"] or "{}")
                if not isinstance(merged_meta, dict):
                    merged_meta = {}
            except (TypeError, ValueError):
                merged_meta = {}
            merged_meta.update(dict(meta_update))
            meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
            conn.execute(
                "UPDATE kube_watch_items SET meta_json = ? WHERE fingerprint = ?",
                (meta_json, fingerprint),
            )
            row = conn.execute(
                "SELECT * FROM kube_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_kube_watch_item(row) if row is not None else None

    def list_kube_watch_items(
        self,
        *,
        status: str | None = None,
        source_type: str | None = None,
        limit: int = 200,
    ) -> list[KubeWatchItem]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM kube_watch_items {where} ORDER BY last_seen_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_kube_watch_item(r) for r in rows]

    def _row_to_agy_watch_item(self, row: sqlite3.Row) -> AgyWatchItem:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return AgyWatchItem(
            fingerprint=str(row["fingerprint"]),
            source_type=str(row["source_type"]),
            host=str(row["host"] or ""),
            version=str(row["version"] or ""),
            status=str(row["status"] or "open"),
            bead_id=str(row["bead_id"] or ""),
            repo_root=str(row["repo_root"] or ""),
            title=str(row["title"] or ""),
            summary=str(row["summary"] or ""),
            first_seen_at=float(row["first_seen_at"]),
            last_seen_at=float(row["last_seen_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            meta=meta,
        )

    def get_agy_watch_item(self, fingerprint: str) -> AgyWatchItem | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agy_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_agy_watch_item(row) if row is not None else None

    def upsert_agy_watch_item(
        self,
        fingerprint: str,
        *,
        source_type: str,
        host: str = "",
        version: str = "",
        status: str = "open",
        bead_id: str = "",
        repo_root: str = "",
        title: str = "",
        summary: str = "",
        now: float | None = None,
        meta: Mapping[str, Any] | None = None,
        clear_bead_id: bool = False,
    ) -> AgyWatchItem:
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(meta or {}), sort_keys=True, ensure_ascii=False)
        resolved_at = ts if status == "resolved" else None
        bead_update_sql = (
            "excluded.bead_id"
            if clear_bead_id
            else "CASE WHEN excluded.bead_id != '' THEN excluded.bead_id ELSE agy_watch_items.bead_id END"
        )
        with self._connect() as conn:
            conn.execute(
                f"""
                INSERT INTO agy_watch_items (
                    fingerprint, source_type, host, version, status,
                    bead_id, repo_root, title, summary,
                    first_seen_at, last_seen_at, resolved_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    source_type = excluded.source_type,
                    host = excluded.host,
                    version = excluded.version,
                    status = excluded.status,
                    bead_id = {bead_update_sql},
                    repo_root = CASE
                        WHEN excluded.repo_root != '' THEN excluded.repo_root
                        ELSE agy_watch_items.repo_root
                    END,
                    title = CASE
                        WHEN excluded.title != '' THEN excluded.title
                        ELSE agy_watch_items.title
                    END,
                    summary = excluded.summary,
                    last_seen_at = excluded.last_seen_at,
                    resolved_at = CASE
                        WHEN excluded.status = 'resolved' THEN COALESCE(agy_watch_items.resolved_at, excluded.last_seen_at)
                        ELSE NULL
                    END,
                    meta_json = excluded.meta_json
                """,
                (
                    fingerprint,
                    source_type,
                    host,
                    version,
                    status,
                    bead_id,
                    repo_root,
                    title,
                    summary,
                    ts,
                    ts,
                    resolved_at,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agy_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        assert row is not None
        return self._row_to_agy_watch_item(row)

    def mark_agy_watch_resolved(
        self,
        fingerprint: str,
        *,
        now: float | None = None,
        meta_update: Mapping[str, Any] | None = None,
    ) -> AgyWatchItem | None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            if meta_update:
                existing = conn.execute(
                    "SELECT meta_json FROM agy_watch_items WHERE fingerprint = ? AND status != 'resolved'",
                    (fingerprint,),
                ).fetchone()
                if existing is None:
                    return None
                try:
                    merged_meta = json.loads(existing["meta_json"] or "{}")
                    if not isinstance(merged_meta, dict):
                        merged_meta = {}
                except (TypeError, ValueError):
                    merged_meta = {}
                merged_meta.update(dict(meta_update))
                meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
                cur = conn.execute(
                    """
                    UPDATE agy_watch_items
                    SET status = 'resolved', resolved_at = ?, last_seen_at = ?, meta_json = ?
                    WHERE fingerprint = ? AND status != 'resolved'
                    """,
                    (ts, ts, meta_json, fingerprint),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE agy_watch_items
                    SET status = 'resolved', resolved_at = ?, last_seen_at = ?
                    WHERE fingerprint = ? AND status != 'resolved'
                    """,
                    (ts, ts, fingerprint),
                )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM agy_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_agy_watch_item(row) if row is not None else None

    def list_agy_watch_items(
        self,
        *,
        status: str | None = None,
        source_type: str | None = None,
        host: str | None = None,
        limit: int = 200,
    ) -> list[AgyWatchItem]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(source_type)
        if host is not None:
            clauses.append("host = ?")
            params.append(host)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM agy_watch_items {where} ORDER BY last_seen_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_agy_watch_item(r) for r in rows]

    @staticmethod
    def _row_to_agy_startup_error(row: sqlite3.Row) -> AgyStartupErrorRecord:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return AgyStartupErrorRecord(
            error_id=str(row["error_id"]),
            machine=str(row["machine"] or ""),
            agy_version=str(row["agy_version"] or ""),
            lane_id=str(row["lane_id"]) if row["lane_id"] else None,
            issue_id=str(row["issue_id"] or ""),
            repo_name=str(row["repo_name"] or ""),
            stage=str(row["stage"] or ""),
            role=str(row["role"] or ""),
            pane_id=str(row["pane_id"] or ""),
            error_kind=str(row["error_kind"] or ""),
            expected_model=str(row["expected_model"] or ""),
            propagated_model_label=str(row["propagated_model_label"] or ""),
            model_flag_failed=int(row["model_flag_failed"] or 0),
            model_resolution_errors=int(row["model_resolution_errors"] or 0),
            network_timeouts=int(row["network_timeouts"] or 0),
            ccpa_fallback=bool(row["ccpa_fallback"]),
            recovered=bool(row["recovered"]),
            attempts=int(row["attempts"] or 1),
            err_sig=str(row["err_sig"] or ""),
            log_path=str(row["log_path"] or ""),
            excerpt=str(row["excerpt"] or ""),
            created_at=float(row["created_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            meta=meta,
        )

    def record_agy_startup_error(
        self,
        *,
        error_kind: str,
        machine: str = "",
        agy_version: str = "",
        lane_id: str | None = None,
        issue_id: str = "",
        repo_name: str = "",
        stage: str = "",
        role: str = "",
        pane_id: str = "",
        expected_model: str = "",
        propagated_model_label: str = "",
        model_flag_failed: int = 0,
        model_resolution_errors: int = 0,
        network_timeouts: int = 0,
        ccpa_fallback: bool = False,
        recovered: bool = False,
        attempts: int = 1,
        err_sig: str = "",
        log_path: str = "",
        excerpt: str = "",
        now: float | None = None,
        resolved_at: float | None = None,
        meta: Mapping[str, Any] | None = None,
        error_id: str | None = None,
    ) -> AgyStartupErrorRecord:
        ts = time.time() if now is None else float(now)
        eid = (error_id or "").strip() or f"agyerr-{uuid.uuid4().hex[:12]}"
        res_ts = (ts if recovered else None) if resolved_at is None else float(resolved_at)
        bounded_excerpt = str(excerpt or "").strip()[:500]
        meta_json = json.dumps(dict(meta or {}), sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO agy_startup_errors (
                    error_id, machine, agy_version, lane_id, issue_id, repo_name,
                    stage, role, pane_id, error_kind, expected_model, propagated_model_label,
                    model_flag_failed, model_resolution_errors, network_timeouts,
                    ccpa_fallback, recovered, attempts, err_sig, log_path, excerpt,
                    created_at, resolved_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(error_id) DO UPDATE SET
                    machine = excluded.machine,
                    agy_version = excluded.agy_version,
                    recovered = excluded.recovered,
                    attempts = excluded.attempts,
                    excerpt = CASE WHEN excluded.excerpt != '' THEN excluded.excerpt ELSE agy_startup_errors.excerpt END,
                    resolved_at = excluded.resolved_at,
                    meta_json = excluded.meta_json
                """,
                (
                    eid,
                    str(machine or "").strip(),
                    str(agy_version or "").strip(),
                    lane_id,
                    str(issue_id or ""),
                    str(repo_name or ""),
                    str(stage or ""),
                    str(role or ""),
                    str(pane_id or ""),
                    str(error_kind or "startup_blocked").strip() or "startup_blocked",
                    str(expected_model or ""),
                    str(propagated_model_label or ""),
                    max(0, int(model_flag_failed or 0)),
                    max(0, int(model_resolution_errors or 0)),
                    max(0, int(network_timeouts or 0)),
                    1 if ccpa_fallback else 0,
                    1 if recovered else 0,
                    max(1, int(attempts or 1)),
                    str(err_sig or ""),
                    str(log_path or ""),
                    bounded_excerpt,
                    ts,
                    res_ts,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agy_startup_errors WHERE error_id = ?",
                (eid,),
            ).fetchone()
        assert row is not None
        return self._row_to_agy_startup_error(row)

    def resolve_agy_startup_errors(
        self,
        *,
        lane_id: str | None = None,
        role: str | None = None,
        pane_id: str | None = None,
        error_kinds: Sequence[str] | None = None,
        resolved_by: str = "",
        now: float | None = None,
    ) -> int:
        if self.read_only or not (lane_id or role or pane_id):
            return 0
        clauses = ["recovered = 0"]
        params: list[Any] = []
        if lane_id:
            clauses.append("lane_id = ?")
            params.append(str(lane_id))
        if role:
            clauses.append("role = ?")
            params.append(str(role))
        if pane_id:
            clauses.append("pane_id = ?")
            params.append(str(pane_id))
        if error_kinds is not None:
            kinds = [str(k).strip() for k in error_kinds if str(k).strip()]
            if not kinds:
                return 0
            placeholders = ", ".join("?" for _ in kinds)
            clauses.append(f"error_kind IN ({placeholders})")
            params.extend(kinds)
        ts = time.time() if now is None else float(now)
        resolved_label = str(resolved_by or "").strip()
        where = " AND ".join(clauses)
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT error_id, resolved_at, meta_json FROM agy_startup_errors WHERE {where}",
                    params,
                ).fetchall()
                if not rows:
                    return 0
                for row in rows:
                    new_resolved_at = row["resolved_at"] if row["resolved_at"] is not None else ts
                    if resolved_label:
                        try:
                            meta = json.loads(row["meta_json"] or "{}")
                            if not isinstance(meta, dict):
                                meta = {}
                        except (TypeError, ValueError):
                            meta = {}
                        meta["resolved_by"] = resolved_label
                        new_meta_json = json.dumps(meta, sort_keys=True, ensure_ascii=False)
                        conn.execute(
                            "UPDATE agy_startup_errors SET recovered = 1, resolved_at = ?, meta_json = ? WHERE error_id = ?",
                            (new_resolved_at, new_meta_json, row["error_id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE agy_startup_errors SET recovered = 1, resolved_at = ? WHERE error_id = ?",
                            (new_resolved_at, row["error_id"]),
                        )
                return len(rows)
        except sqlite3.OperationalError:
            return 0

    def list_agy_startup_errors(
        self,
        *,
        since: float | None = None,
        machine: str | None = None,
        agy_version: str | None = None,
        error_kind: str | None = None,
        lane_id: str | None = None,
        unrecovered_only: bool = False,
        limit: int = 500,
    ) -> list[AgyStartupErrorRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(float(since))
        if machine:
            clauses.append("machine = ?")
            params.append(str(machine))
        if agy_version:
            clauses.append("agy_version = ?")
            params.append(str(agy_version))
        if error_kind:
            clauses.append("error_kind = ?")
            params.append(str(error_kind))
        if lane_id:
            clauses.append("lane_id = ?")
            params.append(str(lane_id))
        if unrecovered_only:
            clauses.append("recovered = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM agy_startup_errors {where} ORDER BY created_at DESC LIMIT ?",
                    params,
                ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [self._row_to_agy_startup_error(r) for r in rows]

    @staticmethod
    def _row_to_jev_watch_item(row: sqlite3.Row) -> dict[str, Any]:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return {
            "fingerprint": str(row["fingerprint"]),
            "source_type": str(row["source_type"]),
            "model_id": str(row["model_id"] or ""),
            "status": str(row["status"] or "open"),
            "bead_id": str(row["bead_id"] or ""),
            "repo_root": str(row["repo_root"] or ""),
            "title": str(row["title"] or ""),
            "summary": str(row["summary"] or ""),
            "first_seen_at": float(row["first_seen_at"]),
            "last_seen_at": float(row["last_seen_at"]),
            "resolved_at": float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            "meta": meta,
        }

    def get_jev_watch_item(self, fingerprint: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jev_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        return self._row_to_jev_watch_item(row) if row is not None else None

    def upsert_jev_watch_item(
        self,
        *,
        fingerprint: str,
        source_type: str,
        model_id: str = "",
        status: str = "open",
        bead_id: str = "",
        repo_root: str = "",
        title: str = "",
        summary: str = "",
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(meta or {}), sort_keys=True, ensure_ascii=False)
        resolved_at = ts if status == "resolved" else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jev_watch_items (
                    fingerprint, source_type, model_id, status,
                    bead_id, repo_root, title, summary,
                    first_seen_at, last_seen_at, resolved_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    source_type = excluded.source_type,
                    model_id = excluded.model_id,
                    status = excluded.status,
                    bead_id = CASE
                        WHEN excluded.bead_id != '' THEN excluded.bead_id
                        ELSE jev_watch_items.bead_id
                    END,
                    repo_root = CASE
                        WHEN excluded.repo_root != '' THEN excluded.repo_root
                        ELSE jev_watch_items.repo_root
                    END,
                    title = CASE
                        WHEN excluded.title != '' THEN excluded.title
                        ELSE jev_watch_items.title
                    END,
                    summary = excluded.summary,
                    last_seen_at = excluded.last_seen_at,
                    resolved_at = CASE
                        WHEN excluded.status = 'resolved' THEN COALESCE(jev_watch_items.resolved_at, excluded.last_seen_at)
                        ELSE NULL
                    END,
                    meta_json = excluded.meta_json
                """,
                (
                    fingerprint,
                    source_type,
                    model_id,
                    status,
                    bead_id,
                    repo_root,
                    title,
                    summary,
                    ts,
                    ts,
                    resolved_at,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM jev_watch_items WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        assert row is not None
        return self._row_to_jev_watch_item(row)

    def mark_jev_watch_resolved(
        self,
        fingerprint: str,
        *,
        summary: str = "",
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT summary, meta_json FROM jev_watch_items WHERE fingerprint = ? AND status != 'resolved'",
                (fingerprint,),
            ).fetchone()
            if existing is None:
                return False
            next_summary = summary if summary else str(existing["summary"] or "")
            if meta:
                try:
                    merged_meta = json.loads(existing["meta_json"] or "{}")
                    if not isinstance(merged_meta, dict):
                        merged_meta = {}
                except (TypeError, ValueError):
                    merged_meta = {}
                merged_meta.update(dict(meta))
                meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
            else:
                meta_json = str(existing["meta_json"] or "{}")
            cur = conn.execute(
                """
                UPDATE jev_watch_items
                SET status = 'resolved', summary = ?, resolved_at = ?, last_seen_at = ?, meta_json = ?
                WHERE fingerprint = ? AND status != 'resolved'
                """,
                (next_summary, ts, ts, meta_json, fingerprint),
            )
        return cur.rowcount > 0

    def list_jev_watch_items(
        self,
        *,
        status: str | None = None,
        source_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM jev_watch_items {where} ORDER BY last_seen_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_jev_watch_item(r) for r in rows]

    @staticmethod
    def _row_to_thinker_watch_item(row: sqlite3.Row) -> ThinkerWatchItem:
        return ThinkerWatchItem(
            item_key=str(row["item_key"]),
            item_type=str(row["item_type"] or "thought"),
            thought_id=str(row["thought_id"] or ""),
            action_id=str(row["action_id"] or ""),
            stage=str(row["stage"] or ""),
            status=str(row["status"] or "pending"),
            entry_kind=str(row["entry_kind"] or ""),
            work_mode=str(row["work_mode"] or ""),
            stage2_model_tier=str(row["stage2_model_tier"] or ""),
            outcome_status=str(row["outcome_status"] or ""),
            resolved_repo=str(row["resolved_repo"] or ""),
            matched_candidate_key=str(row["matched_candidate_key"] or ""),
            bead_id=str(row["bead_id"] or ""),
            last_error=str(row["last_error"] or ""),
            attempts=int(row["attempts"] or 0),
            first_seen_at=float(row["first_seen_at"]),
            last_seen_at=float(row["last_seen_at"]),
            completed_at=float(row["completed_at"]) if row["completed_at"] is not None else None,
            meta_json=str(row["meta_json"] or "{}"),
        )

    def get_thinker_watch_item(self, item_key: str) -> ThinkerWatchItem | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
        return self._row_to_thinker_watch_item(row) if row is not None else None

    def upsert_thinker_watch_item(
        self,
        item_key: str,
        *,
        item_type: str = "thought",
        thought_id: str = "",
        action_id: str = "",
        stage: str = "",
        status: str = "pending",
        entry_kind: str = "",
        work_mode: str = "",
        stage2_model_tier: str = "",
        outcome_status: str = "",
        resolved_repo: str = "",
        matched_candidate_key: str = "",
        bead_id: str = "",
        last_error: str = "",
        increment_attempts: bool = False,
        now: float | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> ThinkerWatchItem:
        ts = time.time() if now is None else float(now)
        err_val = str(last_error)[:4000] if last_error else ""
        attempt_delta = 1 if increment_attempts else 0
        completed_at = ts if status == "completed" else None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT meta_json FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            merged_meta: dict[str, Any] = {}
            if existing is not None:
                try:
                    parsed = json.loads(existing["meta_json"] or "{}")
                    if isinstance(parsed, dict):
                        merged_meta = parsed
                except (TypeError, ValueError):
                    merged_meta = {}
            if meta:
                merged_meta.update(dict(meta))
            meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO thinker_watch_items (
                    item_key, item_type, thought_id, action_id, stage, status,
                    entry_kind, work_mode, stage2_model_tier, outcome_status,
                    resolved_repo, matched_candidate_key, bead_id, last_error,
                    attempts, first_seen_at, last_seen_at, completed_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_key) DO UPDATE SET
                    item_type = CASE
                        WHEN excluded.item_type != '' THEN excluded.item_type
                        ELSE thinker_watch_items.item_type
                    END,
                    thought_id = CASE
                        WHEN excluded.thought_id != '' THEN excluded.thought_id
                        ELSE thinker_watch_items.thought_id
                    END,
                    action_id = CASE
                        WHEN excluded.action_id != '' THEN excluded.action_id
                        ELSE thinker_watch_items.action_id
                    END,
                    stage = CASE
                        WHEN excluded.stage != '' THEN excluded.stage
                        ELSE thinker_watch_items.stage
                    END,
                    status = CASE
                        WHEN excluded.status != '' THEN excluded.status
                        ELSE thinker_watch_items.status
                    END,
                    entry_kind = CASE
                        WHEN excluded.entry_kind != '' THEN excluded.entry_kind
                        ELSE thinker_watch_items.entry_kind
                    END,
                    work_mode = CASE
                        WHEN excluded.work_mode != '' THEN excluded.work_mode
                        ELSE thinker_watch_items.work_mode
                    END,
                    stage2_model_tier = CASE
                        WHEN excluded.stage2_model_tier != '' THEN excluded.stage2_model_tier
                        ELSE thinker_watch_items.stage2_model_tier
                    END,
                    outcome_status = CASE
                        WHEN excluded.outcome_status != '' THEN excluded.outcome_status
                        ELSE thinker_watch_items.outcome_status
                    END,
                    resolved_repo = CASE
                        WHEN excluded.resolved_repo != '' THEN excluded.resolved_repo
                        ELSE thinker_watch_items.resolved_repo
                    END,
                    matched_candidate_key = CASE
                        WHEN excluded.matched_candidate_key != '' THEN excluded.matched_candidate_key
                        ELSE thinker_watch_items.matched_candidate_key
                    END,
                    bead_id = CASE
                        WHEN excluded.bead_id != '' THEN excluded.bead_id
                        ELSE thinker_watch_items.bead_id
                    END,
                    last_error = CASE
                        WHEN excluded.last_error != '' THEN excluded.last_error
                        ELSE thinker_watch_items.last_error
                    END,
                    attempts = thinker_watch_items.attempts + ?,
                    last_seen_at = excluded.last_seen_at,
                    completed_at = CASE
                        WHEN excluded.status = 'completed' THEN COALESCE(thinker_watch_items.completed_at, excluded.last_seen_at)
                        ELSE thinker_watch_items.completed_at
                    END,
                    meta_json = excluded.meta_json
                """,
                (
                    item_key,
                    item_type,
                    thought_id,
                    action_id,
                    stage,
                    status,
                    entry_kind,
                    work_mode,
                    stage2_model_tier,
                    outcome_status,
                    resolved_repo,
                    matched_candidate_key,
                    bead_id,
                    err_val,
                    attempt_delta,
                    ts,
                    ts,
                    completed_at,
                    meta_json,
                    attempt_delta,
                ),
            )
            row = conn.execute(
                "SELECT * FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
        assert row is not None
        return self._row_to_thinker_watch_item(row)

    def mark_thinker_watch_completed(
        self,
        item_key: str,
        *,
        stage: str = "completed",
        outcome_status: str = "",
        resolved_repo: str = "",
        bead_id: str = "",
        now: float | None = None,
        meta_update: Mapping[str, Any] | None = None,
    ) -> ThinkerWatchItem | None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT meta_json FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            if existing is None:
                return None
            try:
                merged_meta = json.loads(existing["meta_json"] or "{}")
                if not isinstance(merged_meta, dict):
                    merged_meta = {}
            except (TypeError, ValueError):
                merged_meta = {}
            if meta_update:
                merged_meta.update(dict(meta_update))
            meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                UPDATE thinker_watch_items
                SET status = 'completed',
                    completed_at = ?,
                    last_seen_at = ?,
                    last_error = '',
                    stage = CASE WHEN ? != '' THEN ? ELSE stage END,
                    outcome_status = CASE WHEN ? != '' THEN ? ELSE outcome_status END,
                    resolved_repo = CASE WHEN ? != '' THEN ? ELSE resolved_repo END,
                    bead_id = CASE WHEN ? != '' THEN ? ELSE bead_id END,
                    meta_json = ?
                WHERE item_key = ?
                """,
                (
                    ts,
                    ts,
                    stage,
                    stage,
                    outcome_status,
                    outcome_status,
                    resolved_repo,
                    resolved_repo,
                    bead_id,
                    bead_id,
                    meta_json,
                    item_key,
                ),
            )
            row = conn.execute(
                "SELECT * FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
        return self._row_to_thinker_watch_item(row) if row is not None else None

    def mark_thinker_watch_failed(
        self,
        item_key: str,
        *,
        error: str,
        stage: str = "",
        increment_attempts: bool = True,
        now: float | None = None,
        meta_update: Mapping[str, Any] | None = None,
    ) -> ThinkerWatchItem | None:
        ts = time.time() if now is None else float(now)
        attempt_delta = 1 if increment_attempts else 0
        err_val = str(error)[:4000]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT meta_json FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            if existing is None:
                return None
            try:
                merged_meta = json.loads(existing["meta_json"] or "{}")
                if not isinstance(merged_meta, dict):
                    merged_meta = {}
            except (TypeError, ValueError):
                merged_meta = {}
            if meta_update:
                merged_meta.update(dict(meta_update))
            meta_json = json.dumps(merged_meta, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                UPDATE thinker_watch_items
                SET status = 'failed',
                    last_error = ?,
                    last_seen_at = ?,
                    stage = CASE WHEN ? != '' THEN ? ELSE stage END,
                    attempts = attempts + ?,
                    meta_json = ?
                WHERE item_key = ?
                """,
                (
                    err_val,
                    ts,
                    stage,
                    stage,
                    attempt_delta,
                    meta_json,
                    item_key,
                ),
            )
            row = conn.execute(
                "SELECT * FROM thinker_watch_items WHERE item_key = ?",
                (item_key,),
            ).fetchone()
        return self._row_to_thinker_watch_item(row) if row is not None else None

    def list_thinker_watch_items(
        self,
        *,
        status: str | None = None,
        item_type: str | None = None,
        thought_id: str | None = None,
        limit: int = 200,
    ) -> list[ThinkerWatchItem]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if item_type is not None:
            clauses.append("item_type = ?")
            params.append(item_type)
        if thought_id is not None:
            clauses.append("thought_id = ?")
            params.append(thought_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM thinker_watch_items {where} ORDER BY last_seen_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_thinker_watch_item(r) for r in rows]

    def _row_to_proactive_triage(self, row: sqlite3.Row) -> ProactiveTriageRecord:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}
        return ProactiveTriageRecord(
            dedupe_key=row["dedupe_key"],
            issue_id=row["issue_id"],
            repo=row["repo"],
            machine=row["machine"],
            verdict=row["verdict"],
            reason=row["reason"],
            evidence=row["evidence"],
            bead_updated_at=row["bead_updated_at"],
            triaged_at=float(row["triaged_at"]),
            snooze_until=float(row["snooze_until"]),
            meta=meta,
        )

    def upsert_proactive_triage(
        self,
        *,
        dedupe_key: str,
        issue_id: str,
        verdict: str,
        repo: str = "",
        machine: str = "",
        reason: str = "",
        evidence: str = "",
        bead_updated_at: str = "",
        snooze_until: float = 0.0,
        meta: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> ProactiveTriageRecord:
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(meta or {}), ensure_ascii=False, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO proactive_triage (
                    dedupe_key, issue_id, repo, machine, verdict, reason, evidence,
                    bead_updated_at, triaged_at, snooze_until, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    issue_id = excluded.issue_id,
                    repo = CASE WHEN excluded.repo != '' THEN excluded.repo ELSE proactive_triage.repo END,
                    machine = CASE WHEN excluded.machine != '' THEN excluded.machine ELSE proactive_triage.machine END,
                    verdict = excluded.verdict,
                    reason = excluded.reason,
                    evidence = excluded.evidence,
                    bead_updated_at = CASE WHEN excluded.bead_updated_at != '' THEN excluded.bead_updated_at ELSE proactive_triage.bead_updated_at END,
                    triaged_at = excluded.triaged_at,
                    snooze_until = excluded.snooze_until,
                    meta_json = excluded.meta_json
                """,
                (
                    dedupe_key,
                    issue_id,
                    repo,
                    machine,
                    verdict,
                    reason,
                    evidence,
                    bead_updated_at,
                    ts,
                    float(snooze_until),
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM proactive_triage WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        assert row is not None
        return self._row_to_proactive_triage(row)

    def get_proactive_triage(self, dedupe_key: str) -> ProactiveTriageRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proactive_triage WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        return self._row_to_proactive_triage(row) if row is not None else None

    def list_proactive_triage(
        self,
        *,
        verdict: str | None = None,
        limit: int = 500,
    ) -> list[ProactiveTriageRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if verdict is not None:
            clauses.append("verdict = ?")
            params.append(verdict)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM proactive_triage {where} ORDER BY triaged_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_proactive_triage(r) for r in rows]

    def delete_proactive_triage(self, dedupe_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM proactive_triage WHERE dedupe_key = ?",
                (dedupe_key,),
            )
        return cur.rowcount > 0

    def _row_to_proactive_proposal(self, row: sqlite3.Row) -> ProactiveProposalRecord:
        meta = self._parse_json(row["meta_json"], {})
        return ProactiveProposalRecord(
            dedupe_key=str(row["dedupe_key"]),
            kind=str(row["kind"] or "bead"),
            issue_id=str(row["issue_id"]),
            title=str(row["title"] or ""),
            priority=int(row["priority"] if row["priority"] is not None else 2),
            repo=str(row["repo"] or ""),
            repo_path=str(row["repo_path"] or ""),
            machine=str(row["machine"] or ""),
            recommended_model=str(row["recommended_model"] or "Gemini Helium (Low)"),
            tier_reason=str(row["tier_reason"] or ""),
            status=str(row["status"] or "pending"),
            delivered=bool(row["delivered"]),
            fallback_target=str(row["fallback_target"] or ""),
            verdict=str(row["verdict"] or ""),
            reason=str(row["reason"] or ""),
            alert_id=str(row["alert_id"] or ""),
            lane_id=str(row["lane_id"] or ""),
            proposed_at=float(row["proposed_at"]),
            updated_at=float(row["updated_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            meta=meta,
        )

    def upsert_proactive_proposal(
        self,
        *,
        dedupe_key: str,
        issue_id: str,
        kind: str = "bead",
        title: str = "",
        priority: int = 2,
        repo: str = "",
        repo_path: str = "",
        machine: str = "",
        recommended_model: str = "Gemini Helium (Low)",
        tier_reason: str = "",
        status: str = "pending",
        delivered: bool = False,
        fallback_target: str = "",
        verdict: str = "",
        reason: str = "",
        alert_id: str = "",
        lane_id: str = "",
        meta: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> ProactiveProposalRecord:
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(meta or {}), ensure_ascii=False, sort_keys=True)
        resolved_at = ts if status != "pending" else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO proactive_proposals (
                    dedupe_key, kind, issue_id, title, priority, repo, repo_path, machine,
                    recommended_model, tier_reason, status, delivered, fallback_target,
                    verdict, reason, alert_id, lane_id, proposed_at, updated_at, resolved_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    kind = excluded.kind,
                    issue_id = excluded.issue_id,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE proactive_proposals.title END,
                    priority = excluded.priority,
                    repo = CASE WHEN excluded.repo != '' THEN excluded.repo ELSE proactive_proposals.repo END,
                    repo_path = CASE WHEN excluded.repo_path != '' THEN excluded.repo_path ELSE proactive_proposals.repo_path END,
                    machine = CASE WHEN excluded.machine != '' THEN excluded.machine ELSE proactive_proposals.machine END,
                    recommended_model = excluded.recommended_model,
                    tier_reason = excluded.tier_reason,
                    status = excluded.status,
                    delivered = excluded.delivered,
                    fallback_target = CASE WHEN excluded.fallback_target != '' THEN excluded.fallback_target ELSE proactive_proposals.fallback_target END,
                    verdict = CASE WHEN excluded.status = 'pending' AND proactive_proposals.status != 'pending' THEN excluded.verdict WHEN excluded.verdict != '' THEN excluded.verdict ELSE proactive_proposals.verdict END,
                    reason = CASE WHEN excluded.status = 'pending' AND proactive_proposals.status != 'pending' THEN excluded.reason ELSE (CASE WHEN excluded.reason != '' THEN excluded.reason ELSE proactive_proposals.reason END) END,
                    alert_id = CASE WHEN excluded.alert_id != '' THEN excluded.alert_id ELSE proactive_proposals.alert_id END,
                    lane_id = CASE WHEN excluded.lane_id != '' THEN excluded.lane_id ELSE proactive_proposals.lane_id END,
                    proposed_at = CASE WHEN proactive_proposals.status != 'pending' AND excluded.status = 'pending' THEN excluded.proposed_at ELSE proactive_proposals.proposed_at END,
                    updated_at = excluded.updated_at,
                    resolved_at = CASE WHEN excluded.status = 'pending' THEN NULL ELSE COALESCE(proactive_proposals.resolved_at, excluded.resolved_at) END,
                    meta_json = excluded.meta_json
                """,
                (
                    dedupe_key,
                    kind,
                    issue_id,
                    title,
                    int(priority),
                    repo,
                    repo_path,
                    machine,
                    recommended_model,
                    tier_reason,
                    status,
                    1 if delivered else 0,
                    fallback_target,
                    verdict,
                    reason,
                    alert_id,
                    lane_id,
                    ts,
                    ts,
                    resolved_at,
                    meta_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM proactive_proposals WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        assert row is not None
        return self._row_to_proactive_proposal(row)

    def get_proactive_proposal(self, dedupe_key: str) -> ProactiveProposalRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proactive_proposals WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        return self._row_to_proactive_proposal(row) if row is not None else None

    def list_proactive_proposals(
        self,
        *,
        status: str | None = None,
        issue_id: str | None = None,
        limit: int = 500,
    ) -> list[ProactiveProposalRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if issue_id is not None:
            clauses.append("issue_id = ?")
            params.append(issue_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM proactive_proposals {where} ORDER BY proposed_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_proactive_proposal(r) for r in rows]

    def resolve_proactive_proposals(
        self,
        *,
        dedupe_key: str | None = None,
        issue_id: str | None = None,
        repo: str | None = None,
        status: str = "resolved",
        verdict: str = "",
        reason: str = "",
        alert_id: str = "",
        lane_id: str = "",
        now: float | None = None,
    ) -> int:
        if dedupe_key is None and issue_id is None:
            raise ValueError("resolve_proactive_proposals requires dedupe_key or issue_id")
        clauses: list[str] = ["status = 'pending'"]
        params: list[Any] = []
        if dedupe_key is not None:
            clauses.append("dedupe_key = ?")
            params.append(dedupe_key)
        if issue_id is not None:
            clauses.append("issue_id = ?")
            params.append(issue_id)
        if repo is not None:
            clauses.append("(repo = '' OR repo = ?)")
            params.append(repo)
        ts = time.time() if now is None else float(now)
        where = " AND ".join(clauses)
        with self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE proactive_proposals
                SET status = ?,
                    verdict = CASE WHEN ? != '' THEN ? ELSE verdict END,
                    reason = CASE WHEN ? != '' THEN ? ELSE reason END,
                    alert_id = CASE WHEN ? != '' THEN ? ELSE alert_id END,
                    lane_id = CASE WHEN ? != '' THEN ? ELSE lane_id END,
                    updated_at = ?,
                    resolved_at = ?
                WHERE {where}
                """,
                [status, verdict, verdict, reason, reason, alert_id, alert_id, lane_id, lane_id, ts, ts, *params],
            )
            return int(cur.rowcount or 0)

    def link_proactive_proposal_alert(
        self,
        dedupe_key: str,
        alert_id: str,
        *,
        fallback_target: str = "",
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE proactive_proposals
                SET alert_id = ?,
                    fallback_target = CASE WHEN ? != '' THEN ? ELSE fallback_target END,
                    updated_at = ?
                WHERE dedupe_key = ?
                """,
                (alert_id, fallback_target, fallback_target, ts, dedupe_key),
            )

    @staticmethod
    def _row_to_wiki_queue(row: sqlite3.Row) -> WikiQueueRecord:
        try:
            payload = json.loads(row["payload_json"] or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        keys = set(row.keys())
        error_kind = str(row["error_kind"] or "") if "error_kind" in keys else ""
        next_retry_raw = row["next_retry_at"] if "next_retry_at" in keys else None
        return WikiQueueRecord(
            receipt_id=str(row["receipt_id"]),
            lane_id=str(row["lane_id"] or ""),
            source_machine=str(row["source_machine"] or ""),
            repo_name=str(row["repo_name"] or ""),
            commit_sha=str(row["commit_sha"] or ""),
            title=str(row["title"] or ""),
            payload=payload,
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            last_error=str(row["last_error"] or ""),
            applied_sha=str(row["applied_sha"] or ""),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            applied_at=float(row["applied_at"]) if row["applied_at"] is not None else None,
            error_kind=error_kind,
            next_retry_at=float(next_retry_raw) if next_retry_raw is not None else None,
        )

    def enqueue_wiki_delta(
        self,
        receipt_id: str,
        payload: Mapping[str, Any],
        *,
        lane_id: str = "",
        source_machine: str = "",
        repo_name: str = "",
        commit_sha: str = "",
        title: str = "",
        status: str = "pending",
        replace: bool = False,
    ) -> tuple[WikiQueueRecord, bool]:
        now = time.time()
        payload_text = json.dumps(dict(payload), sort_keys=True)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if existing is not None:
                if not replace:
                    return self._row_to_wiki_queue(existing), False
                existing_status = str(existing["status"])
                if existing_status not in ("failed", "pending", "pending_relay"):
                    raise ValueError(
                        f"Cannot replace wiki queue item {receipt_id!r} with status {existing_status!r}"
                    )
                conn.execute(
                    """
                    UPDATE wiki_queue
                    SET lane_id = ?, source_machine = ?, repo_name = ?, commit_sha = ?,
                        title = ?, payload_json = ?, status = ?, attempts = 0, last_error = '',
                        error_kind = '', next_retry_at = NULL,
                        applied_sha = '', updated_at = ?, applied_at = NULL
                    WHERE receipt_id = ?
                    """,
                    (
                        lane_id,
                        source_machine,
                        repo_name,
                        commit_sha,
                        title,
                        payload_text,
                        status,
                        now,
                        receipt_id,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                    (receipt_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_wiki_queue(row), False
            conn.execute(
                """
                INSERT INTO wiki_queue (
                    receipt_id, lane_id, source_machine, repo_name, commit_sha,
                    title, payload_json, status, attempts, last_error,
                    applied_sha, created_at, updated_at, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, ?, NULL)
                """,
                (
                    receipt_id,
                    lane_id,
                    source_machine,
                    repo_name,
                    commit_sha,
                    title,
                    payload_text,
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_wiki_queue(row), True

    def get_wiki_queue_item(self, receipt_id: str) -> WikiQueueRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_wiki_queue(row) if row is not None else None

    def list_wiki_queue(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[WikiQueueRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM wiki_queue {where} ORDER BY created_at DESC, receipt_id ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_wiki_queue(r) for r in rows]

    def claim_next_wiki_queue_item(
        self,
        *,
        now: float | None = None,
        allow_transient_heal: bool = False,
        ignore_backoff: bool = False,
    ) -> WikiQueueRecord | None:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if ignore_backoff:
                row = conn.execute(
                    "SELECT * FROM wiki_queue WHERE status = 'pending' ORDER BY created_at ASC, receipt_id ASC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM wiki_queue
                    WHERE status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY created_at ASC, receipt_id ASC LIMIT 1
                    """,
                    (ts,),
                ).fetchone()
            if row is None and allow_transient_heal:
                candidates = conn.execute(
                    """
                    SELECT * FROM wiki_queue
                    WHERE status = 'failed' AND (error_kind = 'transient' OR error_kind = '')
                    ORDER BY COALESCE(next_retry_at, updated_at) ASC, updated_at ASC, receipt_id ASC
                    """
                ).fetchall()
                for cand in candidates:
                    ek = str(cand["error_kind"] or "")
                    if ek == "":
                        if classify_wiki_error_kind(str(cand["last_error"] or "")) != "transient":
                            continue
                        nra = cand["next_retry_at"]
                        if not ignore_backoff:
                            due_at = float(nra) if nra is not None else (float(cand["updated_at"]) + 60.0)
                            if due_at > ts:
                                continue
                    else:
                        nra = cand["next_retry_at"]
                        if not ignore_backoff and (nra is None or float(nra) > ts):
                            continue
                    row = cand
                    break
            if row is None:
                return None
            receipt_id = str(row["receipt_id"])
            conn.execute(
                """
                UPDATE wiki_queue
                SET status = 'processing', attempts = attempts + 1, updated_at = ?, next_retry_at = NULL
                WHERE receipt_id = ?
                """,
                (ts, receipt_id),
            )
            updated = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        assert updated is not None
        return self._row_to_wiki_queue(updated)

    def has_due_wiki_queue_work(
        self,
        *,
        now: float | None = None,
        include_transient_heal: bool = True,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(wiki_queue)").fetchall()}
            has_retry_cols = "next_retry_at" in cols and "error_kind" in cols
            if not has_retry_cols:
                pending_row = conn.execute(
                    "SELECT 1 FROM wiki_queue WHERE status = 'pending' LIMIT 1"
                ).fetchone()
                return pending_row is not None
            pending_row = conn.execute(
                """
                SELECT 1 FROM wiki_queue
                WHERE status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)
                LIMIT 1
                """,
                (ts,),
            ).fetchone()
            if pending_row is not None:
                return True
            if not include_transient_heal:
                return False
            failed_rows = conn.execute(
                """
                SELECT error_kind, last_error, next_retry_at, updated_at
                FROM wiki_queue
                WHERE status = 'failed' AND (error_kind = 'transient' OR error_kind = '')
                """
            ).fetchall()
            for row in failed_rows:
                ek = str(row["error_kind"] or "")
                nra = row["next_retry_at"]
                if ek == "":
                    if classify_wiki_error_kind(str(row["last_error"] or "")) != "transient":
                        continue
                    due_at = float(nra) if nra is not None else (float(row["updated_at"]) + 60.0)
                    if due_at <= ts:
                        return True
                else:
                    if nra is not None and float(nra) <= ts:
                        return True
        return False

    def reclaim_stale_wiki_processing(
        self,
        *,
        stale_after_s: float = 300.0,
        max_attempts: int = 3,
        force: bool = False,
        cooldown_s: float = 600.0,
    ) -> list[WikiQueueRecord]:
        now = time.time()
        cutoff = now - max(0.0, float(stale_after_s))
        reclaimed: list[WikiQueueRecord] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if force:
                rows = conn.execute(
                    "SELECT * FROM wiki_queue WHERE status = 'processing' ORDER BY created_at ASC, receipt_id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM wiki_queue WHERE status = 'processing' AND updated_at <= ? ORDER BY created_at ASC, receipt_id ASC",
                    (cutoff,),
                ).fetchall()
            for row in rows:
                receipt_id = str(row["receipt_id"])
                attempts = int(row["attempts"])
                if attempts < max(1, int(max_attempts)):
                    new_status = "pending"
                    err = "reclaimed stale processing lock"
                    next_retry_at: float | None = None
                else:
                    new_status = "failed"
                    err = "reclaimed stale processing lock (max attempts exceeded)"
                    next_retry_at = (now + max(0.0, float(cooldown_s))) if cooldown_s > 0 else None
                conn.execute(
                    """
                    UPDATE wiki_queue
                    SET status = ?, last_error = ?, error_kind = 'transient', next_retry_at = ?, updated_at = ?
                    WHERE receipt_id = ?
                    """,
                    (new_status, err, next_retry_at, now, receipt_id),
                )
                updated = conn.execute(
                    "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                    (receipt_id,),
                ).fetchone()
                if updated is not None:
                    reclaimed.append(self._row_to_wiki_queue(updated))
        return reclaimed

    def mark_wiki_queue_relayed(self, receipt_id: str) -> WikiQueueRecord | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE wiki_queue
                SET status = 'relayed', updated_at = ?
                WHERE receipt_id = ? AND status IN ('pending', 'pending_relay')
                """,
                (now, receipt_id),
            )
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_wiki_queue(row) if row is not None else None

    def complete_wiki_queue_item(
        self,
        receipt_id: str,
        *,
        applied_sha: str = "",
    ) -> WikiQueueRecord | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE wiki_queue
                SET status = 'applied', applied_sha = ?, last_error = '', error_kind = '',
                    next_retry_at = NULL, updated_at = ?, applied_at = ?
                WHERE receipt_id = ?
                """,
                (applied_sha, now, now, receipt_id),
            )
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_wiki_queue(row) if row is not None else None

    def fail_wiki_queue_item(
        self,
        receipt_id: str,
        error: str,
        *,
        retryable: bool = True,
        max_attempts: int = 3,
        backoff_s: float = 0.0,
        cooldown_s: float = 600.0,
        error_kind: str = "",
    ) -> WikiQueueRecord | None:
        now = time.time()
        resolved_kind = error_kind or ("transient" if retryable else "validation")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"])
            if retryable and attempts < max(1, int(max_attempts)):
                new_status = "pending"
                next_retry_at: float | None = (now + float(backoff_s)) if backoff_s > 0 else None
            elif retryable:
                new_status = "failed"
                next_retry_at = (now + float(cooldown_s)) if cooldown_s > 0 else None
            else:
                new_status = "failed"
                next_retry_at = None
            conn.execute(
                """
                UPDATE wiki_queue
                SET status = ?, last_error = ?, error_kind = ?, next_retry_at = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (new_status, error[:2000], resolved_kind, next_retry_at, now, receipt_id),
            )
            updated = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_wiki_queue(updated) if updated is not None else None

    def retry_wiki_queue_item(self, receipt_id: str) -> WikiQueueRecord | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE wiki_queue
                SET status = 'pending', attempts = 0, last_error = '', error_kind = '',
                    next_retry_at = NULL, updated_at = ?
                WHERE receipt_id = ?
                """,
                (now, receipt_id),
            )
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_wiki_queue(row) if row is not None else None

    def delete_wiki_queue_item(self, receipt_id: str) -> WikiQueueRecord | None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM wiki_queue WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                return None
            current_status = str(row["status"])
            if current_status in ("applied", "processing"):
                raise ValueError(
                    f"Cannot drop wiki queue item {receipt_id!r} with status {current_status!r}"
                )
            conn.execute("DELETE FROM wiki_queue WHERE receipt_id = ?", (receipt_id,))
        return self._row_to_wiki_queue(row)

    def wiki_queue_summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {
            "pending": 0,
            "pending_relay": 0,
            "relayed": 0,
            "processing": 0,
            "applied": 0,
            "failed": 0,
        }
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM wiki_queue GROUP BY status"
            ).fetchall()
            oldest_row = conn.execute(
                "SELECT MIN(created_at) AS oldest FROM wiki_queue WHERE status = 'pending'"
            ).fetchone()
        total = 0
        for r in rows:
            st = str(r["status"])
            cnt = int(r["cnt"])
            total += cnt
            counts[st] = cnt
        oldest_pending_at = (
            float(oldest_row["oldest"])
            if oldest_row is not None and oldest_row["oldest"] is not None
            else None
        )
        return {
            **counts,
            "total": total,
            "oldest_pending_at": oldest_pending_at,
        }


class PiTeamRunAdapter:
    """Optional thin wrapper over ~/.pi/agent/bin/pi-team-run."""

    def __init__(self, binary: Path | None = None) -> None:
        self.binary = binary or PI_TEAM_RUN

    def available(self) -> bool:
        return self.binary.exists() and os.access(self.binary, os.X_OK)

    def start_run(self, worktree_path: str, issue_id: str, delivery_mode: str) -> str | None:
        if not self.available():
            return None
        cmd = [str(self.binary), "start", worktree_path, "--issue", issue_id]
        if delivery_mode == "local-only":
            cmd.append("--local-only")
        elif delivery_mode == "commit-only":
            cmd.append("--commit-only")
        else:
            cmd.extend(["--with-honcho", "--with-wiki"])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get("run_id"):
                        return str(data["run_id"])
                except ValueError:
                    pass
            if "run_id" in line.lower() or line.startswith("run-"):
                parts = line.split()
                for part in parts:
                    if part.startswith("run-"):
                        return part.strip(",.:")
        return None

    def reserve(self, run_id: str, stage: str) -> bool:
        if not self.available() or not run_id:
            return True
        proc = subprocess.run(
            [str(self.binary), "reserve", run_id, stage],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0


def watch_pid_path(db_path: str | Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "watch.pid"


def watch_lock_path(db_path: str | Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "watch.lock"


def write_watch_pid(db_path: str | Path, pid: int | None = None) -> Path:
    path = watch_pid_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid() if pid is None else int(pid)), encoding="utf-8")
    return path


def remove_watch_pid(db_path: str | Path, pid: int | None = None) -> None:
    path = watch_pid_path(db_path)
    expected = str(os.getpid() if pid is None else int(pid))
    try:
        if path.is_file() and path.read_text(encoding="utf-8").strip() == expected:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def acquire_watch_lock(db_path: str | Path) -> int | None:
    path = watch_lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    write_watch_pid(db_path)
    return fd


def release_watch_lock(db_path: str | Path, fd: int | None) -> None:
    remove_watch_pid(db_path)
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def is_watch_running(db_path: str | Path) -> bool:
    lock_file = watch_lock_path(db_path)
    if lock_file.is_file():
        fd: int | None = None
        try:
            fd = os.open(str(lock_file), os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return True
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    path = watch_pid_path(db_path)
    if not path.is_file():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            cmdline = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
            if "factory-ctl" not in cmdline or "watch" not in cmdline:
                return False
        except OSError:
            pass
    return True


def _is_lane_completed_for_stats(lane: LaneRecord) -> bool:
    return lane.status == "DONE" or (
        lane.status == "CLEANED" and (lane.completed_at is not None or lane.stage == "done")
    )


def _is_lane_active_for_stats(lane: LaneRecord) -> bool:
    return lane.status not in ("DONE", "CLEANED", "CANCELLED")


def compute_model_breakdown(lanes: Sequence[LaneRecord]) -> list[dict[str, Any]]:
    """Compute per-model lane performance attributed to `initial_builder_model`.

    Falls back to `lane.builder_model` for legacy lanes without `initial_builder_model`.
    Preserves all existing breakdown keys and adds non-breaking upgrade/rescue counters.
    """
    groups: dict[str, list[LaneRecord]] = {}
    rescued_total: dict[str, int] = {}
    rescued_completed: dict[str, int] = {}

    for ln in lanes:
        initial = ln.initial_builder_model
        groups.setdefault(initial, []).append(ln)
        if ln.builder_model and ln.builder_model != initial:
            rescued_total[ln.builder_model] = rescued_total.get(ln.builder_model, 0) + 1
            if _is_lane_completed_for_stats(ln):
                rescued_completed[ln.builder_model] = rescued_completed.get(ln.builder_model, 0) + 1

    rows: list[dict[str, Any]] = []
    for key, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        total = len(items)
        completed = sum(1 for ln in items if _is_lane_completed_for_stats(ln))
        active = sum(1 for ln in items if _is_lane_active_for_stats(ln))
        fp_eligible = [ln for ln in items if ln.first_pass_accept is not None]
        fp_rate = (
            round(sum(1 for ln in fp_eligible if ln.first_pass_accept == 1) / len(fp_eligible), 4)
            if fp_eligible
            else None
        )
        avg_repairs = round(sum(ln.repair_rounds for ln in items) / total, 4) if total > 0 else None
        lead_times = [
            max(0.0, ln.completed_at - ln.created_at)
            for ln in items
            if _is_lane_completed_for_stats(ln) and ln.completed_at is not None
        ]
        median_lead = round(statistics.median(lead_times), 3) if lead_times else None
        upgraded_to: dict[str, int] = {}
        for ln in items:
            if ln.builder_model and ln.builder_model != key:
                upgraded_to[ln.builder_model] = upgraded_to.get(ln.builder_model, 0) + 1
        rows.append(
            {
                "key": key,
                "total_lanes": total,
                "completed_lanes": completed,
                "active_lanes": active,
                "first_pass_rate": fp_rate,
                "avg_repair_rounds": avg_repairs,
                "ceo_wakes": sum(ln.ceo_wakes for ln in items),
                "human_escalations": sum(ln.human_escalations for ln in items),
                "median_lead_time_seconds": median_lead,
                "upgraded_lanes": sum(upgraded_to.values()),
                "upgraded_to": dict(sorted(upgraded_to.items())),
                "rescued_lanes": rescued_total.get(key, 0),
                "rescued_completed_lanes": rescued_completed.get(key, 0),
            }
        )
    return rows


def _aggregate_agent_task_group(tasks: Sequence[AgentTaskRecord]) -> dict[str, Any]:
    total = len(tasks)
    completed = sum(1 for t in tasks if t.status == "completed")
    failed = sum(1 for t in tasks if t.status in ("failed", "cancelled"))
    blocked = sum(1 for t in tasks if t.status == "blocked")
    rotated = sum(1 for t in tasks if t.status == "rotated")
    durations = [
        max(0.0, t.ended_at - t.started_at)
        for t in tasks
        if t.ended_at is not None
    ]
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "blocked": blocked,
        "rotated": rotated,
        "completion_rate": round(completed / total, 4) if total > 0 else None,
        "median_duration_seconds": round(statistics.median(durations), 3) if durations else None,
    }


def compute_agent_task_stats(
    tasks: Sequence[AgentTaskRecord],
    *,
    lane_ids: set[str] | None = None,
    since: float | None = None,
) -> dict[str, Any]:
    """Aggregate local and/or federated `AgentTaskRecord` rows into stats schema."""
    filtered = [
        t
        for t in tasks
        if (since is None or t.started_at >= since)
        and (lane_ids is None or t.lane_id in lane_ids)
    ]
    by_status: dict[str, int] = {}
    by_role_items: dict[str, list[AgentTaskRecord]] = {}
    by_model_items: dict[str, list[AgentTaskRecord]] = {}
    by_rm_items: dict[str, list[AgentTaskRecord]] = {}
    for t in filtered:
        by_status[t.status] = by_status.get(t.status, 0) + 1
        by_role_items.setdefault(t.role, []).append(t)
        by_model_items.setdefault(t.model, []).append(t)
        by_rm_items.setdefault(f"{t.role}:{t.model}", []).append(t)
    return {
        "total": len(filtered),
        "by_status": by_status,
        "by_role": {k: _aggregate_agent_task_group(v) for k, v in sorted(by_role_items.items())},
        "by_model": {k: _aggregate_agent_task_group(v) for k, v in sorted(by_model_items.items())},
        "by_role_model": {k: _aggregate_agent_task_group(v) for k, v in sorted(by_rm_items.items())},
    }


def _row_to_dispatch_pipeline(row: sqlite3.Row) -> DispatchPipelineRecord:
    meta_raw = row["meta_json"] if "meta_json" in row.keys() else "{}"
    try:
        meta = json.loads(meta_raw) if meta_raw else {}
        if not isinstance(meta, dict):
            meta = {}
    except ValueError:
        meta = {}
    completed_raw = row["completed_at"]
    return DispatchPipelineRecord(
        pipeline_id=str(row["pipeline_id"]),
        title=str(row["title"] or ""),
        repo=str(row["repo"] or ""),
        repo_path=str(row["repo_path"] or ""),
        source=str(row["source"] or "bead"),
        status=str(row["status"] or "pending"),
        epic_id=str(row["epic_id"] or ""),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        completed_at=float(completed_raw) if completed_raw is not None else None,
        meta=meta,
    )


def _row_to_dispatch_item(row: sqlite3.Row) -> DispatchItemRecord:
    def _load_list(val: Any) -> tuple[str, ...]:
        if not val:
            return ()
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return tuple(str(x) for x in parsed if str(x).strip())
        except ValueError:
            pass
        return ()

    def _load_dict(val: Any) -> dict[str, Any]:
        if not val:
            return {}
        try:
            parsed = json.loads(val)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        return {}

    paused_raw = row["paused_at"]
    dl_raw = row["dead_lettered_at"]
    comp_raw = row["completed_at"]
    return DispatchItemRecord(
        item_key=str(row["item_key"]),
        pipeline_id=str(row["pipeline_id"] or ""),
        stage_name=str(row["stage_name"] or ""),
        stage_order=int(row["stage_order"] or 0),
        issue_id=str(row["issue_id"]),
        repo=str(row["repo"]),
        repo_path=str(row["repo_path"] or ""),
        machine=str(row["machine"] or ""),
        title=str(row["title"] or ""),
        body=str(row["body"] or ""),
        labels=_load_list(row["labels_json"]),
        depends_on=_load_list(row["depends_on_json"]),
        source=str(row["source"] or "bead"),
        action_id=str(row["action_id"] or ""),
        lane_id=str(row["lane_id"] or ""),
        release_id=str(row["release_id"] or ""),
        status=str(row["status"] or "pending"),
        priority=int(row["priority"] if row["priority"] is not None else 2),
        human_decision_gate=bool(row["human_decision_gate"]),
        deploy_mode=str(row["deploy_mode"] or ""),
        base_ref=str(row["base_ref"] or ""),
        base_sha=str(row["base_sha"] or ""),
        git_freshness=_load_dict(row["git_freshness_json"]),
        lease_owner=str(row["lease_owner"] or ""),
        lease_expires_at=float(row["lease_expires_at"] or 0.0),
        attempts=int(row["attempts"] or 0),
        consecutive_failures=int(row["consecutive_failures"] or 0),
        max_attempts=int(row["max_attempts"] if row["max_attempts"] is not None else 3),
        next_attempt_at=float(row["next_attempt_at"] or 0.0),
        circuit_open_until=float(row["circuit_open_until"] or 0.0),
        pause_reason=str(row["pause_reason"] or ""),
        paused_at=float(paused_raw) if paused_raw is not None else None,
        last_error=str(row["last_error"] or ""),
        dead_letter_reason=str(row["dead_letter_reason"] or ""),
        dead_lettered_at=float(dl_raw) if dl_raw is not None else None,
        completed_at=float(comp_raw) if comp_raw is not None else None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        meta=_load_dict(row["meta_json"]),
    )


def _attach_dispatch_methods() -> None:
    def upsert_dispatch_pipeline(
        self: FactoryLedger,
        pipeline_id: str,
        *,
        title: str = "",
        repo: str = "",
        repo_path: str = "",
        source: str = "bead",
        status: str = "pending",
        epic_id: str = "",
        completed_at: float | None = None,
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> DispatchPipelineRecord:
        pid = str(pipeline_id).strip()
        if not pid:
            raise ValueError("pipeline_id must not be empty")
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM dispatch_pipelines WHERE pipeline_id = ?",
                (pid,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO dispatch_pipelines (
                        pipeline_id, title, repo, repo_path, source, status,
                        epic_id, created_at, updated_at, completed_at, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        title,
                        repo,
                        repo_path,
                        source,
                        status,
                        epic_id,
                        ts,
                        ts,
                        completed_at,
                        json.dumps(meta or {}, sort_keys=True),
                    ),
                )
            else:
                cur_meta: dict[str, Any] = {}
                try:
                    loaded = json.loads(existing["meta_json"] or "{}")
                    if isinstance(loaded, dict):
                        cur_meta = loaded
                except ValueError:
                    cur_meta = {}
                if meta:
                    cur_meta.update(meta)
                conn.execute(
                    """
                    UPDATE dispatch_pipelines
                    SET title = ?, repo = ?, repo_path = ?, source = ?, status = ?,
                        epic_id = ?, updated_at = ?, completed_at = ?, meta_json = ?
                    WHERE pipeline_id = ?
                    """,
                    (
                        title or str(existing["title"] or ""),
                        repo or str(existing["repo"] or ""),
                        repo_path or str(existing["repo_path"] or ""),
                        source or str(existing["source"] or "bead"),
                        status or str(existing["status"] or "pending"),
                        epic_id or str(existing["epic_id"] or ""),
                        ts,
                        completed_at if completed_at is not None else existing["completed_at"],
                        json.dumps(cur_meta, sort_keys=True),
                        pid,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM dispatch_pipelines WHERE pipeline_id = ?",
                (pid,),
            ).fetchone()
            assert row is not None
            return _row_to_dispatch_pipeline(row)

    def get_dispatch_pipeline(self: FactoryLedger, pipeline_id: str) -> DispatchPipelineRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_pipelines WHERE pipeline_id = ?",
                (str(pipeline_id).strip(),),
            ).fetchone()
            return _row_to_dispatch_pipeline(row) if row is not None else None

    def list_dispatch_pipelines(
        self: FactoryLedger,
        *,
        statuses: Sequence[str] | None = None,
        limit: int = 200,
    ) -> list[DispatchPipelineRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            ph = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({ph})")
            params.extend(str(s) for s in statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM dispatch_pipelines {where} ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_dispatch_pipeline(r) for r in rows]

    def upsert_dispatch_item(
        self: FactoryLedger,
        item_key: str,
        *,
        issue_id: str,
        repo: str,
        pipeline_id: str = "",
        stage_name: str = "",
        stage_order: int = 0,
        repo_path: str = "",
        machine: str = "",
        title: str = "",
        body: str = "",
        labels: Sequence[str] = (),
        depends_on: Sequence[str] = (),
        source: str = "bead",
        action_id: str = "",
        lane_id: str = "",
        release_id: str = "",
        status: str = "pending",
        priority: int = 2,
        human_decision_gate: bool = False,
        deploy_mode: str = "",
        max_attempts: int = 3,
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> DispatchItemRecord:
        key = str(item_key).strip()
        if not key:
            raise ValueError("item_key must not be empty")
        ts = time.time() if now is None else float(now)
        labels_list = sorted({str(x).strip() for x in labels if str(x).strip()})
        deps_list = sorted({str(x).strip() for x in depends_on if str(x).strip()})
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM dispatch_items WHERE item_key = ?",
                (key,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO dispatch_items (
                        item_key, pipeline_id, stage_name, stage_order, issue_id, repo, repo_path,
                        machine, title, body, labels_json, depends_on_json, source, action_id,
                        lane_id, release_id, status, priority, human_decision_gate, deploy_mode,
                        max_attempts, created_at, updated_at, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        pipeline_id,
                        stage_name,
                        int(stage_order),
                        issue_id,
                        repo,
                        repo_path,
                        machine,
                        title,
                        body,
                        json.dumps(labels_list, sort_keys=True),
                        json.dumps(deps_list, sort_keys=True),
                        source,
                        action_id,
                        lane_id,
                        release_id,
                        status,
                        int(priority),
                        1 if human_decision_gate else 0,
                        deploy_mode,
                        max(1, int(max_attempts)),
                        ts,
                        ts,
                        json.dumps(meta or {}, sort_keys=True),
                    ),
                )
            else:
                cur_meta: dict[str, Any] = {}
                try:
                    loaded = json.loads(existing["meta_json"] or "{}")
                    if isinstance(loaded, dict):
                        cur_meta = loaded
                except ValueError:
                    cur_meta = {}
                if meta:
                    cur_meta.update(meta)
                conn.execute(
                    """
                    UPDATE dispatch_items
                    SET pipeline_id = ?, stage_name = ?, stage_order = ?, repo_path = ?,
                        machine = ?, title = ?, body = ?, labels_json = ?, depends_on_json = ?,
                        source = ?, action_id = ?, priority = ?, human_decision_gate = ?,
                        deploy_mode = ?, updated_at = ?, meta_json = ?
                    WHERE item_key = ?
                    """,
                    (
                        pipeline_id or str(existing["pipeline_id"] or ""),
                        stage_name or str(existing["stage_name"] or ""),
                        int(stage_order) if stage_order else int(existing["stage_order"] or 0),
                        repo_path or str(existing["repo_path"] or ""),
                        machine or str(existing["machine"] or ""),
                        title or str(existing["title"] or ""),
                        body or str(existing["body"] or ""),
                        json.dumps(labels_list, sort_keys=True) if labels else existing["labels_json"],
                        json.dumps(deps_list, sort_keys=True) if depends_on else existing["depends_on_json"],
                        source or str(existing["source"] or "bead"),
                        action_id or str(existing["action_id"] or ""),
                        int(priority),
                        1 if (human_decision_gate or bool(existing["human_decision_gate"])) else 0,
                        deploy_mode or str(existing["deploy_mode"] or ""),
                        ts,
                        json.dumps(cur_meta, sort_keys=True),
                        key,
                    ),
                )
            row = conn.execute("SELECT * FROM dispatch_items WHERE item_key = ?", (key,)).fetchone()
            assert row is not None
            return _row_to_dispatch_item(row)

    def get_dispatch_item(self: FactoryLedger, item_key: str) -> DispatchItemRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_items WHERE item_key = ?",
                (str(item_key).strip(),),
            ).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def find_dispatch_item_by_issue(
        self: FactoryLedger,
        issue_id: str,
        *,
        repo: str = "",
    ) -> DispatchItemRecord | None:
        iid = str(issue_id).strip()
        if not iid:
            return None
        with self._connect() as conn:
            if repo:
                row = conn.execute(
                    "SELECT * FROM dispatch_items WHERE issue_id = ? AND repo = ? ORDER BY updated_at DESC LIMIT 1",
                    (iid, str(repo).strip()),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM dispatch_items WHERE issue_id = ? ORDER BY updated_at DESC LIMIT 1",
                    (iid,),
                ).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def find_dispatch_item_by_lane(self: FactoryLedger, lane_id: str) -> DispatchItemRecord | None:
        lid = str(lane_id).strip()
        if not lid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_items WHERE lane_id = ? ORDER BY updated_at DESC LIMIT 1",
                (lid,),
            ).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def list_dispatch_items(
        self: FactoryLedger,
        *,
        statuses: Sequence[str] | None = None,
        pipeline_id: str | None = None,
        repo: str | None = None,
        limit: int = 500,
    ) -> list[DispatchItemRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            ph = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({ph})")
            params.extend(str(s) for s in statuses)
        if pipeline_id is not None:
            clauses.append("pipeline_id = ?")
            params.append(str(pipeline_id))
        if repo is not None:
            clauses.append("repo = ?")
            params.append(str(repo))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM dispatch_items {where}
                ORDER BY priority ASC, stage_order ASC, created_at ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [_row_to_dispatch_item(r) for r in rows]

    def update_dispatch_item(
        self: FactoryLedger,
        item_key: str,
        **fields: Any,
    ) -> DispatchItemRecord | None:
        allowed = {
            "pipeline_id",
            "stage_name",
            "stage_order",
            "repo_path",
            "machine",
            "title",
            "body",
            "labels",
            "depends_on",
            "source",
            "action_id",
            "lane_id",
            "release_id",
            "status",
            "priority",
            "human_decision_gate",
            "deploy_mode",
            "base_ref",
            "base_sha",
            "git_freshness",
            "lease_owner",
            "lease_expires_at",
            "attempts",
            "consecutive_failures",
            "max_attempts",
            "next_attempt_at",
            "circuit_open_until",
            "pause_reason",
            "paused_at",
            "last_error",
            "dead_letter_reason",
            "dead_lettered_at",
            "completed_at",
            "updated_at",
            "meta",
            "meta_update",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown dispatch_items fields: {sorted(unknown)}")
        key = str(item_key).strip()
        if not key:
            return None
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM dispatch_items WHERE item_key = ?",
                (key,),
            ).fetchone()
            if existing is None:
                return None
            sets: list[str] = []
            params: list[Any] = []
            for k, v in fields.items():
                if k == "labels":
                    sets.append("labels_json = ?")
                    params.append(json.dumps(sorted({str(x).strip() for x in v if str(x).strip()}), sort_keys=True))
                elif k == "depends_on":
                    sets.append("depends_on_json = ?")
                    params.append(json.dumps(sorted({str(x).strip() for x in v if str(x).strip()}), sort_keys=True))
                elif k == "git_freshness":
                    sets.append("git_freshness_json = ?")
                    params.append(json.dumps(dict(v or {}), sort_keys=True))
                elif k == "human_decision_gate":
                    sets.append("human_decision_gate = ?")
                    params.append(1 if v else 0)
                elif k == "meta":
                    sets.append("meta_json = ?")
                    params.append(json.dumps(dict(v or {}), sort_keys=True))
                elif k == "meta_update":
                    cur_meta: dict[str, Any] = {}
                    try:
                        loaded = json.loads(existing["meta_json"] or "{}")
                        if isinstance(loaded, dict):
                            cur_meta = loaded
                    except ValueError:
                        cur_meta = {}
                    if isinstance(v, Mapping):
                        cur_meta.update(v)
                    sets.append("meta_json = ?")
                    params.append(json.dumps(cur_meta, sort_keys=True))
                else:
                    sets.append(f"{k} = ?")
                    params.append(v)
            if "updated_at" not in fields:
                sets.append("updated_at = ?")
                params.append(time.time())
            if sets:
                params.append(key)
                conn.execute(
                    f"UPDATE dispatch_items SET {', '.join(sets)} WHERE item_key = ?",
                    params,
                )
            row = conn.execute("SELECT * FROM dispatch_items WHERE item_key = ?", (key,)).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def acquire_dispatch_lease(
        self: FactoryLedger,
        item_key: str,
        *,
        owner: str,
        lease_seconds: float,
        now: float | None = None,
    ) -> DispatchItemRecord | None:
        key = str(item_key).strip()
        own = str(owner).strip()
        if not key or not own:
            return None
        ts = time.time() if now is None else float(now)
        expires = ts + max(1.0, float(lease_seconds))
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE dispatch_items
                SET status = 'leased',
                    lease_owner = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE item_key = ?
                  AND status = 'pending'
                  AND next_attempt_at <= ?
                  AND circuit_open_until <= ?
                  AND (lease_expires_at <= ? OR lease_owner = '')
                """,
                (own, expires, ts, key, ts, ts, ts),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM dispatch_items WHERE item_key = ?", (key,)).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def renew_dispatch_lease(
        self: FactoryLedger,
        item_key: str,
        *,
        owner: str,
        lease_seconds: float,
        now: float | None = None,
    ) -> bool:
        key = str(item_key).strip()
        own = str(owner).strip()
        ts = time.time() if now is None else float(now)
        expires = ts + max(1.0, float(lease_seconds))
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE dispatch_items
                SET lease_expires_at = ?, updated_at = ?
                WHERE item_key = ? AND status = 'leased' AND lease_owner = ?
                """,
                (expires, ts, key, own),
            )
            return cur.rowcount == 1

    def release_dispatch_lease(
        self: FactoryLedger,
        item_key: str,
        *,
        owner: str | None = None,
        next_status: str = "pending",
        now: float | None = None,
    ) -> DispatchItemRecord | None:
        key = str(item_key).strip()
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            if owner:
                cur = conn.execute(
                    """
                    UPDATE dispatch_items
                    SET status = ?, lease_owner = '', lease_expires_at = 0.0, updated_at = ?
                    WHERE item_key = ? AND lease_owner = ?
                    """,
                    (next_status, ts, key, str(owner)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE dispatch_items
                    SET status = ?, lease_owner = '', lease_expires_at = 0.0, updated_at = ?
                    WHERE item_key = ?
                    """,
                    (next_status, ts, key),
                )
            if cur.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM dispatch_items WHERE item_key = ?", (key,)).fetchone()
            return _row_to_dispatch_item(row) if row is not None else None

    def list_expired_dispatch_leases(
        self: FactoryLedger,
        *,
        now: float | None = None,
    ) -> list[DispatchItemRecord]:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM dispatch_items
                WHERE status = 'leased' AND lease_expires_at <= ?
                ORDER BY lease_expires_at ASC, created_at ASC
                """,
                (ts,),
            ).fetchall()
            return [_row_to_dispatch_item(r) for r in rows]

    def recompute_dispatch_pipeline_state(
        self: FactoryLedger,
        pipeline_id: str,
        *,
        now: float | None = None,
    ) -> DispatchPipelineRecord | None:
        pid = str(pipeline_id).strip()
        if not pid:
            return None
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            prow = conn.execute(
                "SELECT * FROM dispatch_pipelines WHERE pipeline_id = ?",
                (pid,),
            ).fetchone()
            if prow is None:
                return None
            irows = conn.execute(
                "SELECT status FROM dispatch_items WHERE pipeline_id = ?",
                (pid,),
            ).fetchall()
            statuses = [str(r["status"]) for r in irows]
            completed_at: float | None = None
            if not statuses:
                new_status = str(prow["status"] or "pending")
            elif all(s == "completed" for s in statuses):
                new_status = "completed"
                completed_at = float(prow["completed_at"]) if prow["completed_at"] is not None else ts
            elif all(s in ("completed", "cancelled") for s in statuses):
                new_status = "completed" if any(s == "completed" for s in statuses) else "cancelled"
                completed_at = float(prow["completed_at"]) if prow["completed_at"] is not None else ts
            elif any(s == "dead_letter" for s in statuses):
                new_status = "dead_letter"
            elif any(s == "paused_human_decision" for s in statuses):
                new_status = "paused_human_decision"
            elif any(s == "paused_manual_deploy" for s in statuses):
                new_status = "paused_manual_deploy"
            elif any(s in ("leased", "running") for s in statuses):
                new_status = "running"
            else:
                new_status = "pending"
            conn.execute(
                """
                UPDATE dispatch_pipelines
                SET status = ?, completed_at = ?, updated_at = ?
                WHERE pipeline_id = ?
                """,
                (new_status, completed_at, ts, pid),
            )
            updated = conn.execute(
                "SELECT * FROM dispatch_pipelines WHERE pipeline_id = ?",
                (pid,),
            ).fetchone()
            return _row_to_dispatch_pipeline(updated) if updated is not None else None

    FactoryLedger.upsert_dispatch_pipeline = upsert_dispatch_pipeline  # type: ignore[attr-defined]
    FactoryLedger.get_dispatch_pipeline = get_dispatch_pipeline  # type: ignore[attr-defined]
    FactoryLedger.list_dispatch_pipelines = list_dispatch_pipelines  # type: ignore[attr-defined]
    FactoryLedger.upsert_dispatch_item = upsert_dispatch_item  # type: ignore[attr-defined]
    FactoryLedger.get_dispatch_item = get_dispatch_item  # type: ignore[attr-defined]
    FactoryLedger.find_dispatch_item_by_issue = find_dispatch_item_by_issue  # type: ignore[attr-defined]
    FactoryLedger.find_dispatch_item_by_lane = find_dispatch_item_by_lane  # type: ignore[attr-defined]
    FactoryLedger.list_dispatch_items = list_dispatch_items  # type: ignore[attr-defined]
    FactoryLedger.update_dispatch_item = update_dispatch_item  # type: ignore[attr-defined]
    FactoryLedger.acquire_dispatch_lease = acquire_dispatch_lease  # type: ignore[attr-defined]
    FactoryLedger.renew_dispatch_lease = renew_dispatch_lease  # type: ignore[attr-defined]
    FactoryLedger.release_dispatch_lease = release_dispatch_lease  # type: ignore[attr-defined]
    FactoryLedger.list_expired_dispatch_leases = list_expired_dispatch_leases  # type: ignore[attr-defined]
    FactoryLedger.recompute_dispatch_pipeline_state = recompute_dispatch_pipeline_state  # type: ignore[attr-defined]


_attach_dispatch_methods()


def _attach_niche_promotion_methods() -> None:
    def get_niche_promotion(self: FactoryLedger, idempotency_key: str) -> dict[str, Any] | None:
        key = str(idempotency_key or "").strip()
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM niche_promotions WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "idempotency_key": str(row["idempotency_key"]),
            "cluster_id": row["cluster_id"],
            "repo": str(row["repo"] or ""),
            "repo_path": str(row["repo_path"] or ""),
            "issue_id": str(row["issue_id"] or ""),
            "title": str(row["title"] or ""),
            "requested_by": str(row["requested_by"] or ""),
            "note": str(row["note"] or ""),
            "payload": self._parse_json(row["payload_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def record_niche_promotion(
        self: FactoryLedger,
        *,
        idempotency_key: str,
        cluster_id: int | None,
        repo: str,
        repo_path: str,
        issue_id: str,
        title: str,
        requested_by: str,
        note: str,
        payload: Mapping[str, Any],
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        payload_str = json.dumps(dict(payload), sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO niche_promotions (
                    idempotency_key, cluster_id, repo, repo_path, issue_id,
                    title, requested_by, note, payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    cluster_id = excluded.cluster_id,
                    repo = excluded.repo,
                    repo_path = excluded.repo_path,
                    issue_id = excluded.issue_id,
                    title = excluded.title,
                    requested_by = excluded.requested_by,
                    note = excluded.note,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    idempotency_key,
                    cluster_id,
                    repo,
                    repo_path,
                    issue_id,
                    title,
                    requested_by,
                    note,
                    payload_str,
                    ts,
                    ts,
                ),
            )
            conn.commit()
        saved = get_niche_promotion(self, idempotency_key)
        assert saved is not None
        return saved

    def list_niche_promotions(self: FactoryLedger, *, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM niche_promotions
                    ORDER BY created_at DESC, idempotency_key DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [
            {
                "idempotency_key": str(row["idempotency_key"]),
                "cluster_id": row["cluster_id"],
                "repo": str(row["repo"] or ""),
                "repo_path": str(row["repo_path"] or ""),
                "issue_id": str(row["issue_id"] or ""),
                "title": str(row["title"] or ""),
                "requested_by": str(row["requested_by"] or ""),
                "note": str(row["note"] or ""),
                "payload": self._parse_json(row["payload_json"], {}),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def summarize_niche_promotions(self: FactoryLedger, *, recent_limit: int = 5) -> dict[str, Any]:
        safe_limit = max(0, int(recent_limit))
        try:
            with self._connect() as conn:
                total_row = conn.execute("SELECT COUNT(*) AS cnt FROM niche_promotions").fetchone()
                total = int(total_row["cnt"]) if total_row is not None else 0
                rows = (
                    conn.execute(
                        """
                        SELECT idempotency_key, cluster_id, repo, issue_id, title, requested_by, created_at, updated_at
                        FROM niche_promotions
                        ORDER BY created_at DESC, idempotency_key DESC
                        LIMIT ?
                        """,
                        (safe_limit,),
                    ).fetchall()
                    if safe_limit > 0
                    else []
                )
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {"total": 0, "recent": []}
            raise
        return {
            "total": total,
            "recent": [
                {
                    "idempotency_key": str(row["idempotency_key"]),
                    "cluster_id": row["cluster_id"],
                    "repo": str(row["repo"] or ""),
                    "issue_id": str(row["issue_id"] or ""),
                    "title": str(row["title"] or ""),
                    "requested_by": str(row["requested_by"] or ""),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ],
        }

    FactoryLedger.get_niche_promotion = get_niche_promotion  # type: ignore[attr-defined]
    FactoryLedger.record_niche_promotion = record_niche_promotion  # type: ignore[attr-defined]
    FactoryLedger.list_niche_promotions = list_niche_promotions  # type: ignore[attr-defined]
    FactoryLedger.summarize_niche_promotions = summarize_niche_promotions  # type: ignore[attr-defined]


_attach_niche_promotion_methods()
