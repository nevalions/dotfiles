"""SQLite state store, global wiki lock, and pi-team-run wrapper for factory-ctl."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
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

CREATE INDEX IF NOT EXISTS idx_events_lane_created ON events (lane_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_events_kind_created ON events (kind, created_at, id);
"""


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
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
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
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _row_to_lane(row: sqlite3.Row) -> LaneRecord:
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
    ) -> LaneRecord:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lanes (
                    lane_id, issue_id, repo_root, repo_name, worktree_path, branch,
                    base_branch, base_sha, delivery_mode, delivery_style, lane_count,
                    builder_model, workspace_id, orch_pane, brain_pane, build_pane,
                    pi_run_id, stage, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'plan', 'RUN', ?, ?)
                """,
                (
                    lane_id, issue_id, repo_root, repo_name, worktree_path, branch,
                    base_branch, base_sha, delivery_mode, delivery_style, lane_count,
                    builder_model, workspace_id, orch_pane, brain_pane, build_pane,
                    pi_run_id, now, now,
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
            "builder_model", "completed_at",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported lane field: {k}")
            if k == "finding_counts":
                updates["finding_counts_json"] = json.dumps(v, sort_keys=True)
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
