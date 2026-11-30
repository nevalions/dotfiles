"""SQLite state store, global wiki lock, and pi-team-run wrapper for factory-ctl."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Iterator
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

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id TEXT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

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
    deploy_log_path TEXT,
    kube_pr_number INTEGER,
    kube_pr_url TEXT,
    kube_merge_sha TEXT,
    previous_pins_json TEXT NOT NULL DEFAULT '{}',
    rollback_cmd TEXT,
    rollout_detail TEXT,
    last_notified_key TEXT,
    error_summary TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_events_lane_created ON events (lane_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_events_kind_created ON events (kind, created_at, id);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_lane ON agent_tasks (lane_id, started_at, id);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks (status, started_at);
CREATE INDEX IF NOT EXISTS idx_token_usage_lane ON token_usage (lane_id, scope);
CREATE INDEX IF NOT EXISTS idx_token_usage_scope ON token_usage (scope, recorded_at);
CREATE INDEX IF NOT EXISTS idx_releases_status ON releases (status, updated_at);
CREATE INDEX IF NOT EXISTS idx_releases_repo_commit ON releases (repo_name, commit_sha);
"""

_LANE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("pipeline_version", "TEXT"),
    ("pipeline_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("failure_category", "TEXT"),
    ("experiment_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("prompt_variant", "TEXT"),
)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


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

    def to_dict(self) -> dict[str, Any]:
        return {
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

    def to_dict(self) -> dict[str, Any]:
        return {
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

    def to_dict(self) -> dict[str, Any]:
        return {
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "lane_id": self.lane_id,
            "kind": self.kind,
            "payload": self.payload,
            "created_at": self.created_at,
        }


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

    @property
    def current_stage(self) -> dict[str, Any] | None:
        if 0 <= self.current_stage_idx < len(self.stages):
            stage = self.stages[self.current_stage_idx]
            return stage if isinstance(stage, dict) else None
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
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
            "deploy_log_path": self.deploy_log_path,
            "kube_pr_number": self.kube_pr_number,
            "kube_pr_url": self.kube_pr_url,
            "kube_merge_sha": self.kube_merge_sha,
            "previous_pins": dict(self.previous_pins),
            "rollback_cmd": self.rollback_cmd,
            "rollout_detail": self.rollout_detail,
            "last_notified_key": self.last_notified_key,
            "error_summary": self.error_summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


class FactoryLedger:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        _ensure_private_dir(self.db_path.parent)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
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
                "SELECT COUNT(*) AS n FROM lanes WHERE status NOT IN ('DONE', 'CLEANED', 'CANCELLED')"
            ).fetchone()
        return int(row["n"])

    def update_lane(self, lane_id: str, **fields: Any) -> LaneRecord:
        allowed = {
            "workspace_id", "orch_pane", "brain_pane", "build_pane", "pi_run_id",
            "stage", "status", "repair_rounds", "finding_counts", "ceo_wakes",
            "human_escalations", "jev_overrides", "first_pass_accept",
            "last_candidate_sha", "last_ceo_wake_key", "blocker_summary",
            "builder_model", "completed_at", "pipeline_version", "pipeline_meta",
            "failure_category", "experiments", "prompt_variant",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported lane field: {k}")
            if k == "finding_counts":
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
            "deploy_log_path",
            "kube_pr_number",
            "kube_pr_url",
            "kube_merge_sha",
            "previous_pins",
            "rollback_cmd",
            "rollout_detail",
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
