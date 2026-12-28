#!/usr/bin/env python3
"""Offline unit and integration tests for AutoDispatcher and stage advancer."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.beads import BeadIssue  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.dashboard import summarize_event  # noqa: E402
from lib.dispatcher import (  # noqa: E402
    AutoDispatcher,
    DispatcherConfig,
    extract_pipeline_metadata,
    is_pipeline_eligible_bead,
    load_dispatcher_config,
    save_dispatcher_config,
    summarize_dispatcher_state,
    update_dispatcher_config,
)
from lib.fleet import FleetConfig  # noqa: E402
from lib.git_freshness import SpawnBaseResolution  # noqa: E402
from lib.hq_snapshot import build_config_snapshot, build_hq_snapshot, collect_hq_snapshot  # noqa: E402
from lib.ledger import EventRecord, FactoryLedger  # noqa: E402
from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick  # noqa: E402
from lib.thinker_watch import ThinkerWatchConfig, ThinkerWatcher, save_thinker_watch_config  # noqa: E402


@dataclass
class _FakeSnap:
    machine: str
    ok: bool = True
    lanes: tuple = ()
    releases: tuple = ()
    beads_snapshot: dict | None = None
    max_lanes: int = 2
    max_held_lanes: int = 2


@dataclass
class _FakeRelease:
    release_id: str
    issue_id: str = ""
    lane_id: str = ""
    status: str = "watching_ci"
    deploy_mode: str = "auto"
    updated_at: float = 100.0
    meta: dict | None = None


@dataclass
class _FakeLane:
    lane_id: str
    issue_id: str
    repo_name: str
    repo_root: str
    worktree_path: str
    machine: str = ""
    status: str = "RUN"
    stage: str = "plan"
    updated_at: float = 100.0


class _FakeThinkerClient:
    def __init__(self, *, manual_override: bool = False) -> None:
        self.manual_override = manual_override
        self.calls: list[dict] = []

    def report_bead_action_progress(self, action_id: str, **kwargs):
        self.calls.append({"action_id": action_id, **kwargs})
        if self.manual_override:
            return {"applied": False, "ignored_reason": "manual_override_active"}
        return {"applied": True, "last_synced_at": "2026-12-28T15:00:00Z"}


def _create_test_lane(
    ledger: FactoryLedger,
    *,
    lane_id: str,
    issue_id: str,
    repo_name: str,
    repo_root: str | Path,
    worktree_path: str | Path,
    branch: str = "",
    stage: str = "plan",
    status: str = "RUN",
):
    lane = ledger.create_lane(
        lane_id=lane_id,
        issue_id=issue_id,
        repo_name=repo_name,
        repo_root=str(repo_root),
        worktree_path=str(worktree_path),
        branch=branch or f"factory/{issue_id}",
        base_branch="main",
        base_sha="a" * 40,
        delivery_mode="deliver",
        delivery_style="local_squash_no_ci",
        lane_count=2,
        builder_model="gemini-helium-high",
    )
    updates = {}
    if stage:
        updates["stage"] = stage
    if status:
        updates["status"] = status
    if updates:
        lane = ledger.update_lane(lane.lane_id, **updates)
    return lane


def _fresh_base_res(ref: str = "origin/main", sha: str = "a" * 40) -> SpawnBaseResolution:
    return SpawnBaseResolution(
        base_ref=ref,
        base_sha=sha,
        default_branch="main",
        remote="origin",
        source="origin_fresh",
        fetch_attempted=True,
        fetch_ok=True,
        fetch_error="",
        fallback_used=False,
        primary_branch="main",
        primary_behind_count=0,
        primary_ahead_count=0,
        primary_dirty=False,
        warning="",
    )


def _failed_origin_res(err: str = "connection refused") -> SpawnBaseResolution:
    return SpawnBaseResolution(
        base_ref="main",
        base_sha="b" * 40,
        default_branch="main",
        remote="origin",
        source="local_default",
        fetch_attempted=True,
        fetch_ok=False,
        fetch_error=err,
        fallback_used=True,
        primary_branch="main",
        primary_behind_count=1,
        primary_ahead_count=0,
        primary_dirty=False,
        warning=f"Failed to fetch origin/main ({err})",
    )


def _local_only_res(sha: str = "c" * 40) -> SpawnBaseResolution:
    return SpawnBaseResolution(
        base_ref="main",
        base_sha=sha,
        default_branch="main",
        remote="origin",
        source="local_default",
        fetch_attempted=False,
        fetch_ok=None,
        fetch_error="",
        fallback_used=True,
        primary_branch="main",
        primary_behind_count=None,
        primary_ahead_count=None,
        primary_dirty=False,
        warning="No remote 'origin' configured",
    )


class TestDispatcherConfig(unittest.TestCase):
    def test_defaults_disabled_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "dispatcher.json"
            cfg = load_dispatcher_config(cfg_path, env={})
            self.assertFalse(cfg.enabled)
            self.assertFalse(cfg.paused)
            self.assertTrue(cfg.require_origin_fresh)

            cfg_env = load_dispatcher_config(
                cfg_path,
                env={"FACTORY_DISPATCHER_ENABLED": "1", "FACTORY_DISPATCHER_PAUSED": "true"},
            )
            self.assertTrue(cfg_env.enabled)
            self.assertTrue(cfg_env.paused)

            save_dispatcher_config(DispatcherConfig(enabled=True, max_concurrent_lanes=5), cfg_path)
            updated = update_dispatcher_config({"paused": True}, config_path=cfg_path)
            self.assertTrue(updated.enabled)
            self.assertTrue(updated.paused)
            self.assertEqual(updated.max_concurrent_lanes, 5)
            mode = oct(cfg_path.stat().st_mode & 0o777)
            self.assertEqual(mode, "0o600")

    def test_invalid_config_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                save_dispatcher_config(
                    DispatcherConfig(base_backoff_s=120.0, max_backoff_s=10.0),
                    Path(tmp) / "bad.json",
                )


class TestPipelineMetadata(unittest.TestCase):
    def test_extracts_labels_and_kv_lines(self) -> None:
        cand = {
            "issue_id": "nb-1",
            "title": "Build landing page",
            "status": "open",
            "labels": ["pipeline:niche-1", "stage:2", "deploy-mode:manual", "auto-factory"],
            "description": (
                "Implement site.\n"
                "stage_order: 2\n"
                "depends_on: nb-0, nb-0b\n"
                "human_decision_gate: true\n"
            ),
        }
        meta = extract_pipeline_metadata(cand)
        self.assertEqual(meta["pipeline_id"], "niche-1")
        self.assertEqual(meta["stage_name"], "2")
        self.assertEqual(meta["stage_order"], 2)
        self.assertEqual(meta["depends_on"], ("nb-0", "nb-0b"))
        self.assertTrue(meta["human_decision_gate"])
        self.assertEqual(meta["deploy_mode"], "manual")
        self.assertTrue(is_pipeline_eligible_bead(cand, DispatcherConfig(enabled=True)))

    def test_excludes_epics_and_closed(self) -> None:
        cfg = DispatcherConfig(enabled=True)
        epic = {"status": "open", "issue_type": "epic", "labels": ["auto-factory"], "title": "Epic"}
        closed = {"status": "closed", "labels": ["auto-factory"], "title": "Done"}
        self.assertFalse(is_pipeline_eligible_bead(epic, cfg))
        self.assertFalse(is_pipeline_eligible_bead(closed, cfg))


class TestLedgerLeasesAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_atomic_lease_race_prevention_and_renewal(self) -> None:
        self.ledger.upsert_dispatch_item("demo:d-1", issue_id="d-1", repo="demo", status="pending", now=100.0)
        results: list[str] = []
        lock = threading.Lock()

        def _grab(owner: str) -> None:
            rec = self.ledger.acquire_dispatch_lease("demo:d-1", owner=owner, lease_seconds=60.0, now=101.0)
            if rec is not None:
                with lock:
                    results.append(owner)

        threads = [threading.Thread(target=_grab, args=(f"w{i}",)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 1)
        winner = results[0]
        self.assertTrue(self.ledger.renew_dispatch_lease("demo:d-1", owner=winner, lease_seconds=120.0, now=110.0))
        self.assertFalse(self.ledger.renew_dispatch_lease("demo:d-1", owner="intruder", lease_seconds=120.0, now=110.0))
        rel = self.ledger.release_dispatch_lease("demo:d-1", owner=winner, next_status="pending", now=115.0)
        self.assertIsNotNone(rel)
        assert rel is not None
        self.assertEqual(rel.status, "pending")
        self.assertEqual(rel.lease_owner, "")

    def test_expired_lease_attaches_existing_lane_without_duplicate_spawn(self) -> None:
        self.ledger.upsert_dispatch_item("demo:d-2", issue_id="d-2", repo="demo", status="pending", now=100.0)
        self.ledger.acquire_dispatch_lease("demo:d-2", owner="crashed-pid", lease_seconds=10.0, now=100.0)
        lane = _create_test_lane(
            self.ledger,
            lane_id="d-2",
            issue_id="d-2",
            repo_name="demo",
            repo_root="/tmp/demo",
            worktree_path="/tmp/wt-d-2",
            branch="factory/d-2",
        )
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True),
            discover_repos_fn=lambda: [],
            collect_beads_fn=lambda _r: {"beads": [], "closed_issues": {}},
            now_fn=lambda: 200.0,
        )
        recovered = disp.recover_expired_leases(now=200.0)
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["action"], "attached_existing_lane")
        item = self.ledger.get_dispatch_item("demo:d-2")
        assert item is not None
        self.assertEqual(item.status, "running")
        self.assertEqual(item.lane_id, lane.lane_id)
        self.assertEqual(item.attempts, 0)

    def test_expired_lease_without_lane_backs_off_then_dead_letters(self) -> None:
        cfg = DispatcherConfig(
            enabled=True,
            max_attempts=2,
            base_backoff_s=30.0,
            max_backoff_s=120.0,
            circuit_breaker_threshold=2,
            circuit_breaker_cooldown_s=60.0,
        )
        self.ledger.upsert_dispatch_item(
            "demo:d-3",
            issue_id="d-3",
            repo="demo",
            status="pending",
            max_attempts=2,
            now=100.0,
        )
        disp = AutoDispatcher(self.ledger, config=cfg, now_fn=lambda: 200.0)
        self.ledger.acquire_dispatch_lease("demo:d-3", owner="dead-1", lease_seconds=5.0, now=100.0)
        r1 = disp.recover_expired_leases(now=200.0)
        self.assertEqual(r1[0]["action"], "retry_backoff")
        it1 = self.ledger.get_dispatch_item("demo:d-3")
        assert it1 is not None
        self.assertEqual(it1.attempts, 1)
        self.assertEqual(it1.next_attempt_at, 230.0)

        self.ledger.update_dispatch_item("demo:d-3", status="leased", lease_owner="dead-2", lease_expires_at=240.0, updated_at=240.0)
        r2 = disp.recover_expired_leases(now=250.0)
        self.assertEqual(r2[0]["action"], "dead_letter")
        alerts = self.ledger.list_alerts(open_only=True)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].source, "dispatcher_dead_letter")
        self.assertEqual(alerts[0].dedupe_key, "dispatcher:dead_letter:demo:d-3")


class TestAutoDispatcherOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "demo"
        self.repo.mkdir()
        self.ledger = FactoryLedger(db_path=self.root / "state.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_origin_fresh_required_retries_and_dead_letters_while_local_only_spawns(self) -> None:
        now_box = [1000.0]
        spawned: list[str] = []

        def _spawn(repo_root: Path, issue_id: str, **_kwargs):
            spawned.append(issue_id)
            return _create_test_lane(
                self.ledger,
                lane_id=issue_id,
                issue_id=issue_id,
                repo_name=repo_root.name,
                repo_root=str(repo_root),
                worktree_path=str(self.root / f"wt-{issue_id}"),
                branch=f"factory/{issue_id}",
            )

        cfg = DispatcherConfig(
            enabled=True,
            require_origin_fresh=True,
            max_attempts=2,
            base_backoff_s=10.0,
            circuit_breaker_threshold=2,
            circuit_breaker_cooldown_s=20.0,
        )
        disp = AutoDispatcher(
            self.ledger,
            config=cfg,
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"beads": [], "closed_issues": {}},
            resolve_base_fn=lambda _p, _b: _failed_origin_res("offline"),
            spawn_fn=_spawn,
            now_fn=lambda: now_box[0],
        )
        disp.enqueue_item(repo="demo", issue_id="f-1", repo_path=str(self.repo), max_attempts=2, now=now_box[0])
        res1 = disp.tick()
        self.assertEqual(res1["spawned"], [])
        self.assertEqual(spawned, [])
        it1 = self.ledger.get_dispatch_item("demo:f-1")
        assert it1 is not None
        self.assertEqual(it1.status, "retry_backoff")
        self.assertIn("origin_fetch_failed", it1.last_error)

        now_box[0] = 1050.0
        res2 = disp.tick()
        self.assertEqual(len(res2["dead_lettered"]), 1)
        it2 = self.ledger.get_dispatch_item("demo:f-1")
        assert it2 is not None
        self.assertEqual(it2.status, "dead_letter")

        requeued = disp.requeue_item("demo:f-1", now=1060.0)
        assert requeued is not None
        self.assertEqual(requeued.status, "pending")
        self.assertEqual(requeued.attempts, 0)
        self.assertEqual(len(self.ledger.list_alerts(open_only=True)), 0)

        disp._resolve_base_fn = lambda _p, _b: _local_only_res()
        now_box[0] = 1070.0
        res3 = disp.tick()
        self.assertEqual(len(res3["spawned"]), 1)
        it3 = self.ledger.get_dispatch_item("demo:f-1")
        assert it3 is not None
        self.assertEqual(it3.status, "running")
        self.assertEqual(it3.base_ref, "main")
        self.assertEqual(it3.git_freshness["source"], "local_default")

    def test_multi_stage_pipeline_chaining_and_in_lane_advance(self) -> None:
        now_box = [2000.0]
        advanced_lanes: list[str] = []
        spawned_ids: list[str] = []
        wt1 = self.root / "wt-s1"
        (wt1 / ".factory").mkdir(parents=True)
        (wt1 / ".factory" / "plan.md").write_text("# Plan\n", encoding="utf-8")

        def _spawn(repo_root: Path, issue_id: str, **_kwargs):
            spawned_ids.append(issue_id)
            return _create_test_lane(
                self.ledger,
                lane_id=issue_id,
                issue_id=issue_id,
                repo_name=repo_root.name,
                repo_root=str(repo_root),
                worktree_path=str(wt1 if issue_id == "s1" else self.root / f"wt-{issue_id}"),
                branch=f"factory/{issue_id}",
                stage="plan",
                status="RUN",
            )

        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=2, auto_advance_lanes=True),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"beads": [], "closed_issues": {}},
            resolve_base_fn=lambda _p, _b: _fresh_base_res(),
            spawn_fn=_spawn,
            advance_lane_fn=lambda lid: advanced_lanes.append(lid),
            now_fn=lambda: now_box[0],
        )
        disp.register_pipeline(
            "niche-alpha",
            title="Niche site",
            repo="demo",
            repo_path=str(self.repo),
            stages=[
                {"issue_id": "s1", "stage_name": "research", "stage_order": 1},
                {"issue_id": "s2", "stage_name": "build", "stage_order": 2, "depends_on": ["s1"]},
            ],
            now=now_box[0],
        )
        r1 = disp.tick()
        self.assertEqual([s["item_key"] for s in r1["spawned"]], ["demo:s1"])
        self.assertEqual(self.ledger.get_dispatch_item("demo:s2").status, "waiting_deps")  # type: ignore[union-attr]

        now_box[0] = 2010.0
        r2 = disp.tick()
        self.assertEqual(advanced_lanes, ["s1"])
        self.assertEqual(len(r2["advanced"]), 1)

        self.ledger.update_lane("s1", status="DONE", stage="done")
        now_box[0] = 2020.0
        r3 = disp.tick()
        self.assertEqual([c["item_key"] for c in r3["completed"]], ["demo:s1"])
        self.assertEqual([s["item_key"] for s in r3["spawned"]], ["demo:s2"])
        self.assertEqual(self.ledger.get_dispatch_pipeline("niche-alpha").status, "running")  # type: ignore[union-attr]

        self.ledger.update_lane("s2", status="CLEANED", stage="done")
        now_box[0] = 2030.0
        r4 = disp.tick()
        self.assertEqual(r4["pipelines_completed"], ["niche-alpha"])
        self.assertEqual(self.ledger.get_dispatch_pipeline("niche-alpha").status, "completed")  # type: ignore[union-attr]
        events = [e.kind for e in self.ledger.list_events(limit=100)]
        self.assertIn("dispatcher_pipeline_completed", events)

        idle = disp.tick()
        self.assertTrue(idle["ok"])
        self.assertEqual(idle["spawned"], [])
        self.assertEqual(
            len([e for e in self.ledger.list_events(limit=200) if e.kind == "dispatcher_tick"]),
            4,
        )

    def test_discovery_respects_disabled_repos_allow_repos_and_headroom(self) -> None:
        beads = [
            {
                "id": "b-ok",
                "title": "Ready task",
                "status": "open",
                "repo": "demo",
                "repo_path": str(self.repo),
                "labels": ["auto-factory"],
            },
            {
                "id": "b-blocked",
                "title": "Blocked task",
                "status": "open",
                "repo": "demo",
                "repo_path": str(self.repo),
                "labels": ["auto-factory"],
                "blocked_by": ["b-ok"],
            },
            {
                "id": "b-skip",
                "title": "Disabled repo task",
                "status": "open",
                "repo": "blocked-repo",
                "repo_path": str(self.root / "blocked-repo"),
                "labels": ["auto-factory"],
            },
            {
                "id": "b-second",
                "title": "Second ready",
                "status": "open",
                "repo": "demo",
                "repo_path": str(self.repo),
                "labels": ["auto-factory"],
                "priority": 3,
            },
        ]
        spawned: list[str] = []
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=1, inherit_proactive_disabled_repos=True),
            proactive_config=ProactiveConfig(disabled_repos=("blocked-repo",)),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"beads": beads, "closed_issues": {}},
            resolve_base_fn=lambda _p, _b: _fresh_base_res(),
            spawn_fn=lambda repo_root, issue_id, **_k: (
                spawned.append(issue_id),
                _create_test_lane(
                    self.ledger,
                    lane_id=issue_id,
                    issue_id=issue_id,
                    repo_name=repo_root.name,
                    repo_root=str(repo_root),
                    worktree_path=str(self.root / f"wt-{issue_id}"),
                    branch=f"factory/{issue_id}",
                ),
            )[1],
            now_fn=lambda: 3000.0,
        )
        res = disp.tick()
        self.assertEqual(spawned, ["b-ok"])
        self.assertEqual(len(res["spawned"]), 1)
        self.assertIsNone(self.ledger.get_dispatch_item("blocked-repo:b-skip"))
        self.assertEqual(self.ledger.get_dispatch_item("demo:b-blocked").status, "waiting_deps")  # type: ignore[union-attr]
        self.assertEqual(self.ledger.get_dispatch_item("demo:b-second").status, "pending")  # type: ignore[union-attr]

    def test_strict_pause_on_human_decision_and_manual_deploy_only(self) -> None:
        now_box = [4000.0]
        thinker_events: list[dict] = []
        wt_h = self.root / "wt-h1"
        (wt_h / ".factory").mkdir(parents=True)
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=4, sync_thinker_progress=True),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"beads": [], "closed_issues": {}},
            resolve_base_fn=lambda _p, _b: _fresh_base_res(),
            spawn_fn=lambda repo_root, issue_id, **_k: _create_test_lane(
                self.ledger,
                lane_id=issue_id,
                issue_id=issue_id,
                repo_name=repo_root.name,
                repo_root=str(repo_root),
                worktree_path=str(wt_h if issue_id == "h1" else self.root / f"wt-{issue_id}"),
                branch=f"factory/{issue_id}",
            ),
            thinker_sync_fn=lambda **kw: (thinker_events.append(kw), {"applied": True, "action_id": kw.get("action_id")})[1],
            now_fn=lambda: now_box[0],
        )

        disp.register_pipeline(
            "human-pipe",
            repo="demo",
            repo_path=str(self.repo),
            stages=[
                {"issue_id": "h1", "stage_name": "gate", "stage_order": 1, "human_decision_gate": True, "action_id": "ba_1"},
                {"issue_id": "h2", "stage_name": "after", "stage_order": 2, "depends_on": ["h1"]},
            ],
            now=now_box[0],
        )
        r1 = disp.tick()
        self.assertEqual(r1["spawned"], [])
        self.assertEqual(self.ledger.get_dispatch_item("demo:h1").status, "paused_human_decision")  # type: ignore[union-attr]
        self.assertEqual(self.ledger.get_dispatch_item("demo:h2").status, "waiting_deps")  # type: ignore[union-attr]
        self.assertEqual(thinker_events[-1]["impl_status"], "blocked")

        disp.resume_item("demo:h1", now=4010.0)
        now_box[0] = 4011.0
        r2 = disp.tick()
        self.assertEqual([s["item_key"] for s in r2["spawned"]], ["demo:h1"])

        (wt_h / ".factory" / "blocker.json").write_text(json.dumps({"needs_human": True, "reason": "schema_choice"}), encoding="utf-8")
        now_box[0] = 4020.0
        disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:h1").status, "paused_human_decision")  # type: ignore[union-attr]
        (wt_h / ".factory" / "blocker.json").unlink()
        now_box[0] = 4030.0
        disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:h1").status, "running")  # type: ignore[union-attr]

        disp.enqueue_item(repo="demo", issue_id="m1", repo_path=str(self.repo), deploy_mode="manual", action_id="ba_m1", now=4030.0)
        _create_test_lane(
            self.ledger,
            lane_id="m1",
            issue_id="m1",
            repo_name="demo",
            repo_root=str(self.repo),
            worktree_path=str(self.root / "wt-m1"),
            branch="factory/m1",
            status="DONE",
        )
        self.ledger.update_dispatch_item("demo:m1", status="running", lane_id="m1", updated_at=4031.0)
        rel = _FakeRelease(release_id="rel-1", issue_id="m1", lane_id="m1", status="await_deploy_approval", deploy_mode="manual", updated_at=4032.0)
        disp._fleet_snapshots_fn = lambda: [_FakeSnap(machine="w1", releases=(rel,))]
        now_box[0] = 4040.0
        disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:m1").status, "paused_manual_deploy")  # type: ignore[union-attr]
        self.assertEqual(thinker_events[-1]["impl_status"], "deploying")

        rel.status = "deployed"
        rel.updated_at = 4050.0
        now_box[0] = 4050.0
        disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:m1").status, "completed")  # type: ignore[union-attr]
        self.assertEqual(thinker_events[-1]["impl_status"], "done")

    def test_proactive_skips_active_dispatch_keys(self) -> None:
        cand = ProactiveCandidate(
            issue_id="p-1",
            title="Owned by dispatcher",
            priority=1,
            status="open",
            repo="demo",
            repo_path=str(self.repo),
            labels=("auto-factory",),
        )
        cfg = ProactiveConfig(
            enabled=True,
            paused=False,
            mode="propose_and_labeled",
            allow_repos=("demo",),
            master_spawn_policy="always",
        )
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            active_dispatch_keys={"demo:p-1"},
        )
        self.assertEqual(plan.spawn_actions, ())

    def test_discovery_handles_real_beadissue_local_and_remote_plus_allow_repos(self) -> None:
        local_issue = BeadIssue(
            id="bi-local",
            title="Local BeadIssue task",
            status="open",
            priority=1,
            repo="demo",
            repo_path=str(self.repo),
            description="Do local work.",
        )
        local_blocked = BeadIssue(
            id="bi-other",
            title="Disallowed repo task",
            status="open",
            priority=1,
            repo="other",
            repo_path=str(self.root / "other"),
        )
        remote_issue = BeadIssue(
            id="bi-rem",
            title="Remote BeadIssue task",
            status="open",
            priority=1,
            repo="rem-repo",
            repo_path="w1:/remote/rem-repo",
            machine="w1",
        )
        spawned_local: list[str] = []
        spawned_remote: list[dict] = []

        def _labeled_reader(rpath: str | Path, label: str):
            if str(rpath) == str(self.repo) and label == "auto-factory":
                return [local_issue]
            return []

        snap = _FakeSnap(
            machine="w1",
            ok=True,
            max_lanes=2,
            beads_snapshot={
                "issues": [remote_issue],
                "labeled_issues": {"auto-factory": {"w1:/remote/rem-repo": ["bi-rem"]}},
                "closed_issues": {},
            },
        )
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(
                enabled=True,
                max_concurrent_lanes=4,
                allow_repos=("demo", "rem-repo"),
                inherit_proactive_disabled_repos=False,
            ),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {
                "repo_paths": [str(self.repo), str(self.root / "other")],
                "issues": [local_issue, local_blocked],
                "closed_issues": {},
            },
            labeled_reader_fn=_labeled_reader,
            fleet_snapshots_fn=lambda: [snap],
            resolve_base_fn=lambda _p, _b: _fresh_base_res(),
            spawn_fn=lambda repo_root, issue_id, **_k: (
                spawned_local.append(issue_id),
                _create_test_lane(
                    self.ledger,
                    lane_id=issue_id,
                    issue_id=issue_id,
                    repo_name=repo_root.name,
                    repo_root=str(repo_root),
                    worktree_path=str(self.root / f"wt-{issue_id}"),
                    branch=f"factory/{issue_id}",
                ),
            )[1],
            remote_spawn_fn=lambda **kw: (
                spawned_remote.append(kw),
                {"lane_id": kw["issue_id"], "base_ref": "origin/main", "base_sha": "d" * 40},
            )[1],
            now_fn=lambda: 6000.0,
        )
        res = disp.tick()
        self.assertEqual(sorted(s["item_key"] for s in res["spawned"]), ["demo:bi-local", "rem-repo:bi-rem"])
        self.assertEqual(spawned_local, ["bi-local"])
        self.assertEqual(len(spawned_remote), 1)
        self.assertEqual(spawned_remote[0]["machine"], "w1")
        self.assertEqual(spawned_remote[0]["repo_path"], "/remote/rem-repo")
        self.assertIsNone(self.ledger.get_dispatch_item("other:bi-other"))

    def test_remote_spawn_requires_fn_and_zero_slot_worker_does_not_route_locally(self) -> None:
        local_spawns: list[str] = []
        disp_no_remote = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_attempts=1),
            discover_repos_fn=lambda: [],
            collect_beads_fn=lambda _r: {"issues": [], "closed_issues": {}},
            fleet_snapshots_fn=lambda: [_FakeSnap(machine="w1", ok=True, max_lanes=2)],
            spawn_fn=lambda _r, issue_id, **_k: local_spawns.append(issue_id),
            remote_spawn_fn=None,
            now_fn=lambda: 6100.0,
        )
        self.ledger.upsert_dispatch_item(
            "rem-only:r-1",
            issue_id="r-1",
            repo="rem-only",
            repo_path="w1:/srv/rem-only",
            machine="w1",
            status="pending",
            max_attempts=1,
            now=6100.0,
        )
        res1 = disp_no_remote.tick()
        self.assertEqual(local_spawns, [])
        self.assertEqual(len(res1["dead_lettered"]), 1)
        it1 = self.ledger.get_dispatch_item("rem-only:r-1")
        assert it1 is not None
        self.assertIn("remote_spawn_fn_not_configured:w1", it1.dead_letter_reason)

        full_worker_snap = _FakeSnap(
            machine="w2",
            ok=True,
            max_lanes=1,
            lanes=(
                _FakeLane(
                    lane_id="busy-w2",
                    issue_id="busy-1",
                    repo_name="other",
                    repo_root="/srv/other",
                    worktree_path="/srv/wt-busy",
                    machine="w2",
                    status="RUN",
                ),
            ),
        )
        self.ledger.upsert_dispatch_item(
            "rem-only:r-2",
            issue_id="r-2",
            repo="rem-only",
            repo_path="w2:/srv/rem-only",
            machine="w2",
            status="pending",
            now=6200.0,
        )
        disp_busy = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=4),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"repo_paths": [str(self.repo)], "issues": [], "closed_issues": {}},
            fleet_snapshots_fn=lambda: [full_worker_snap],
            spawn_fn=lambda _r, issue_id, **_k: local_spawns.append(issue_id),
            remote_spawn_fn=lambda **_k: {"lane_id": "should-not-run"},
            now_fn=lambda: 6200.0,
        )
        res2 = disp_busy.tick()
        self.assertEqual(res2["spawned"], [])
        self.assertEqual(local_spawns, [])
        self.assertEqual(self.ledger.get_dispatch_item("rem-only:r-2").status, "pending")  # type: ignore[union-attr]

    def test_cancelled_failed_blocked_lane_and_rollout_failed_transitions(self) -> None:
        now_box = [7000.0]
        thinker_events: list[dict] = []
        cfg = DispatcherConfig(
            enabled=True,
            max_attempts=2,
            base_backoff_s=10.0,
            circuit_breaker_threshold=2,
            circuit_breaker_cooldown_s=10.0,
            sync_thinker_progress=True,
        )
        disp = AutoDispatcher(
            self.ledger,
            config=cfg,
            discover_repos_fn=lambda: [],
            collect_beads_fn=lambda _r: {"issues": [], "closed_issues": {}},
            thinker_sync_fn=lambda **kw: (thinker_events.append(kw), {"applied": True, "action_id": kw.get("action_id")})[1],
            now_fn=lambda: now_box[0],
        )

        _create_test_lane(
            self.ledger,
            lane_id="c-1",
            issue_id="c-1",
            repo_name="demo",
            repo_root=self.repo,
            worktree_path=self.root / "wt-c-1",
            status="CANCELLED",
        )
        disp.enqueue_item(repo="demo", issue_id="c-1", repo_path=str(self.repo), action_id="ba_c1", now=7000.0)
        self.ledger.update_dispatch_item("demo:c-1", status="running", lane_id="c-1", updated_at=7000.0)
        disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:c-1").status, "cancelled")  # type: ignore[union-attr]
        self.assertEqual(thinker_events[-1]["impl_status"], "cancelled")

        _create_test_lane(
            self.ledger,
            lane_id="fl-1",
            issue_id="fl-1",
            repo_name="demo",
            repo_root=self.repo,
            worktree_path=self.root / "wt-fl-1",
            status="FAILED",
        )
        disp.enqueue_item(repo="demo", issue_id="fl-1", repo_path=str(self.repo), max_attempts=2, now=7000.0)
        self.ledger.update_dispatch_item("demo:fl-1", status="running", lane_id="fl-1", updated_at=7000.0)
        disp.tick()
        it_fl = self.ledger.get_dispatch_item("demo:fl-1")
        assert it_fl is not None
        self.assertEqual(it_fl.status, "retry_backoff")
        self.assertIn("lane_failed", it_fl.last_error)

        now_box[0] = 7020.0
        res_fl2 = disp.tick()
        self.assertEqual(self.ledger.get_dispatch_item("demo:fl-1").status, "dead_letter")  # type: ignore[union-attr]
        self.assertIn("demo:fl-1", [d["item_key"] for d in res_fl2["dead_lettered"]])

        _create_test_lane(
            self.ledger,
            lane_id="bl-1",
            issue_id="bl-1",
            repo_name="demo",
            repo_root=self.repo,
            worktree_path=self.root / "wt-bl-1",
            status="BLOCKED_LANE",
        )
        disp.enqueue_item(repo="demo", issue_id="bl-1", repo_path=str(self.repo), max_attempts=1, now=7020.0)
        self.ledger.update_dispatch_item("demo:bl-1", status="running", lane_id="bl-1", updated_at=7020.0)
        disp.tick()
        it_bl = self.ledger.get_dispatch_item("demo:bl-1")
        assert it_bl is not None
        self.assertEqual(it_bl.status, "dead_letter")
        self.assertIn("lane_blocked_lane", it_bl.dead_letter_reason)

        _create_test_lane(
            self.ledger,
            lane_id="rf-1",
            issue_id="rf-1",
            repo_name="demo",
            repo_root=self.repo,
            worktree_path=self.root / "wt-rf-1",
            status="DONE",
        )
        disp.enqueue_item(repo="demo", issue_id="rf-1", repo_path=str(self.repo), max_attempts=1, now=7020.0)
        self.ledger.update_dispatch_item("demo:rf-1", status="running", lane_id="rf-1", updated_at=7020.0)
        rel_rf = _FakeRelease(release_id="rel-rf", issue_id="rf-1", lane_id="rf-1", status="rollout_failed", updated_at=7025.0)
        disp._fleet_snapshots_fn = lambda: [_FakeSnap(machine="w1", releases=(rel_rf,))]
        disp.tick()
        it_rf = self.ledger.get_dispatch_item("demo:rf-1")
        assert it_rf is not None
        self.assertEqual(it_rf.status, "dead_letter")
        self.assertIn("rollout_failed", it_rf.dead_letter_reason)

    def test_pre_spawn_attaches_existing_lane_and_skips_closed_bead(self) -> None:
        spawned: list[str] = []
        _create_test_lane(
            self.ledger,
            lane_id="ex-1",
            issue_id="ex-1",
            repo_name="demo",
            repo_root=self.repo,
            worktree_path=self.root / "wt-ex-1",
            status="RUN",
        )
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=0),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {
                "issues": [],
                "closed_issues": {"demo:cl-1": "2026-12-28T12:00:00Z"},
            },
            spawn_fn=lambda _r, issue_id, **_k: spawned.append(issue_id),
            now_fn=lambda: 8000.0,
        )
        disp.enqueue_item(repo="demo", issue_id="ex-1", repo_path=str(self.repo), now=8000.0)
        disp.enqueue_item(repo="demo", issue_id="cl-1", repo_path=str(self.repo), now=8000.0)
        res = disp.tick()
        self.assertEqual(spawned, [])
        it_ex = self.ledger.get_dispatch_item("demo:ex-1")
        assert it_ex is not None
        self.assertEqual(it_ex.status, "running")
        self.assertEqual(it_ex.lane_id, "ex-1")
        self.assertEqual(it_ex.attempts, 0)
        it_cl = self.ledger.get_dispatch_item("demo:cl-1")
        assert it_cl is not None
        self.assertEqual(it_cl.status, "completed")
        self.assertIn("demo:cl-1", [c["item_key"] for c in res["completed"]])

    def test_same_tick_downstream_chaining_lower_priority_and_lease_pipeline_state(self) -> None:
        now_box = [9000.0]
        spawned: list[str] = []
        disp = AutoDispatcher(
            self.ledger,
            config=DispatcherConfig(enabled=True, max_concurrent_lanes=2, max_attempts=1),
            discover_repos_fn=lambda: [self.repo],
            collect_beads_fn=lambda _r: {"issues": [], "closed_issues": {}},
            resolve_base_fn=lambda _p, _b: _fresh_base_res(),
            spawn_fn=lambda repo_root, issue_id, **_k: (
                spawned.append(issue_id),
                _create_test_lane(
                    self.ledger,
                    lane_id=issue_id,
                    issue_id=issue_id,
                    repo_name=repo_root.name,
                    repo_root=str(repo_root),
                    worktree_path=str(self.root / f"wt-{issue_id}"),
                    branch=f"factory/{issue_id}",
                ),
            )[1],
            now_fn=lambda: now_box[0],
        )
        disp.register_pipeline(
            "prio-pipe",
            repo="demo",
            repo_path=str(self.repo),
            stages=[
                {"issue_id": "up-1", "stage_name": "up", "stage_order": 1, "priority": 2},
                {"issue_id": "down-2", "stage_name": "down", "stage_order": 2, "priority": 0, "depends_on": ["up-1"]},
            ],
            now=now_box[0],
        )
        disp.tick()
        self.assertEqual(spawned, ["up-1"])
        self.ledger.update_lane("up-1", status="DONE", stage="done")
        now_box[0] = 9010.0
        r2 = disp.tick()
        self.assertEqual([c["item_key"] for c in r2["completed"]], ["demo:up-1"])
        self.assertEqual([s["item_key"] for s in r2["spawned"]], ["demo:down-2"])

        disp.register_pipeline(
            "lease-pipe",
            repo="demo",
            repo_path=str(self.repo),
            stages=[{"issue_id": "lp-1", "stage_name": "only", "stage_order": 1, "max_attempts": 1}],
            now=9020.0,
        )
        self.ledger.acquire_dispatch_lease("demo:lp-1", owner="crashed", lease_seconds=5.0, now=9020.0)
        now_box[0] = 9050.0
        r3 = disp.tick()
        self.assertEqual(r3["recovered"][0]["pipeline_id"], "lease-pipe")
        self.assertEqual(self.ledger.get_dispatch_pipeline("lease-pipe").status, "dead_letter")  # type: ignore[union-attr]


class TestThinkerSnapshotDashboardCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_thinker_sync_dispatch_progress_and_manual_override(self) -> None:
        tw_cfg_path = self.root / "thinker-watch.json"
        save_thinker_watch_config(ThinkerWatchConfig(enabled=True, worker_id="test-w"), config_path=tw_cfg_path)
        self.ledger.upsert_thinker_watch_item(
            "bead_action:ba_1",
            item_type="bead_action",
            action_id="ba_1",
            bead_id="demo-1",
            resolved_repo="demo",
            status="completed",
        )
        client = _FakeThinkerClient()
        watcher = ThinkerWatcher(
            self.ledger,
            config_path=tw_cfg_path,
            api_client=client,  # type: ignore[arg-type]
            env={"THINKER_FACTORY_TOKEN": "tok-secret"},
            now_fn=lambda: 5000.0,
        )
        r1 = watcher.sync_dispatch_progress(
            action_id="ba_1",
            bead_id="demo-1",
            impl_status="blocked",
            blocker_reason="awaiting_human_decision",
        )
        self.assertTrue(r1["applied"])
        self.assertEqual(client.calls[0]["impl_status"], "blocked")

        client.manual_override = True
        r2 = watcher.sync_dispatch_progress(
            action_id="ba_1",
            bead_id="demo-1",
            impl_status="implementing",
        )
        self.assertFalse(r2["applied"])
        self.assertEqual(r2["ignored_reason"], "manual_override_active")
        r3 = watcher.sync_dispatch_progress(
            action_id="ba_1",
            bead_id="demo-1",
            impl_status="done",
        )
        self.assertFalse(r3["applied"])
        self.assertEqual(len(client.calls), 2)

    def test_thinker_sync_bead_action_progress_enriches_dispatch_state(self) -> None:
        tw_cfg_path = self.root / "thinker-watch.json"
        save_thinker_watch_config(ThinkerWatchConfig(enabled=True, worker_id="test-w"), config_path=tw_cfg_path)
        self.ledger.upsert_thinker_watch_item(
            "bead_action:ba_disp",
            item_type="bead_action",
            action_id="ba_disp",
            bead_id="demo-99",
            resolved_repo="demo",
            status="completed",
        )
        self.ledger.upsert_dispatch_item(
            "demo:demo-99",
            issue_id="demo-99",
            repo="demo",
            pipeline_id="pipe-99",
            stage_name="gate",
            action_id="ba_disp",
            status="paused_human_decision",
            now=5100.0,
        )
        self.ledger.update_dispatch_item(
            "demo:demo-99",
            pause_reason="human_decision_gate:demo-99",
            paused_at=5100.0,
            base_ref="origin/main",
            base_sha="e" * 40,
        )
        client = _FakeThinkerClient()
        watcher = ThinkerWatcher(
            self.ledger,
            config_path=tw_cfg_path,
            api_client=client,  # type: ignore[arg-type]
            env={"THINKER_FACTORY_TOKEN": "tok-secret"},
            now_fn=lambda: 5110.0,
        )
        errors: list[str] = []
        synced = watcher._sync_bead_action_progress(
            client=client,  # type: ignore[arg-type]
            cfg=ThinkerWatchConfig(enabled=True, worker_id="test-w"),
            worker_id="test-w",
            now=5110.0,
            errors=errors,
            lanes=[],
            releases=[],
        )
        self.assertEqual(errors, [])
        self.assertEqual(len(synced), 1)
        call = client.calls[0]
        self.assertEqual(call["impl_status"], "blocked")
        self.assertEqual(call["blocker_reason"], "human_decision_gate:demo-99")
        self.assertEqual(call["detail"]["dispatcher"]["pipeline_id"], "pipe-99")
        self.assertEqual(call["detail"]["dispatcher"]["base_sha"], "e" * 40)

    def test_snapshot_and_dashboard_event_formatting(self) -> None:
        self.ledger.upsert_dispatch_item("demo:s-1", issue_id="s-1", repo="demo", status="pending")
        summary = summarize_dispatcher_state(self.ledger, DispatcherConfig(enabled=True))
        cfg_snap = build_config_snapshot(
            proactive_cfg=ProactiveConfig(),
            fleet_cfg=FleetConfig(),
            dispatcher_cfg=DispatcherConfig(enabled=True),
        )
        self.assertIn("dispatcher", cfg_snap)
        snap = build_hq_snapshot(
            beads_snapshot={"issues": []},
            lanes=[],
            releases=[],
            events=[],
            alerts=[],
            stats_report=None,
            dispatcher_summary=summary,
            config_summary=cfg_snap,
        )
        self.assertEqual(snap["dispatcher"]["items_total"], 1)
        collected = collect_hq_snapshot(
            beads_fn=lambda: {"issues": []},
            ledger=self.ledger,
        )
        self.assertEqual(collected["dispatcher"]["items_total"], 1)

        ev = EventRecord(id=1, lane_id=None, kind="dispatcher_dead_letter", payload={"issue_id": "s-1"}, created_at=1.0)
        text, style = summarize_event(ev)
        self.assertIn("dead-letter", text)
        self.assertEqual(style, "error")

    def test_cli_dispatcher_and_config_commands(self) -> None:
        cfg_path = self.root / "dispatcher.json"
        db_path = self.root / "cli.db"
        env = dict(os.environ)
        env["FACTORY_DISPATCHER_CONFIG"] = str(cfg_path)

        p1 = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "dispatcher", "init", "--enable", "--max-concurrent-lanes", "2"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        data1 = json.loads(p1.stdout)
        self.assertTrue(data1["config"]["enabled"])
        self.assertEqual(data1["config"]["max_concurrent_lanes"], 2)

        p2 = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "dispatcher", "enqueue", "--repo", "demo", "--issue", "cli-1", "--pipeline", "p1", "--human-gate"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(json.loads(p2.stdout)["item"]["item_key"], "demo:cli-1")

        p3 = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "config", "dispatcher", "--paused", "true", "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertTrue(json.loads(p3.stdout)["config"]["paused"])

        p4 = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "dispatcher", "status"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p4.returncode, 0, p4.stderr)
        self.assertEqual(json.loads(p4.stdout)["summary"]["items_total"], 1)

        p5 = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "config", "show", "--local", "--dispatcher-config", str(cfg_path)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(p5.returncode, 0, p5.stderr)
        self.assertIn("dispatcher", json.loads(p5.stdout))

    def test_controller_sync_async_and_operator_decision_resume(self) -> None:
        cfg = DispatcherConfig(enabled=True, poll_interval_s=0.0)
        called = threading.Event()
        tick_calls: list[bool] = []

        class _FakeHerdr:
            dry_run = True
            hc_binary = "hc"

            def agent_list(self):
                return []

            def notification_show(self, *_a, **_k):
                return {}

            def agent_prompt(self, *_a, **_k):
                return {"started": True}

            def space_list(self):
                return []

        class _StubDispatcher:
            def __init__(self, ledger: FactoryLedger) -> None:
                self.ledger = ledger

            def tick(self, *, force: bool = False, dry_run: bool | None = None):
                tick_calls.append(force)
                called.set()
                return {"ok": True, "skipped": False, "spawned": []}

        ctrl_sync = FactoryController(
            ledger=self.ledger,
            herdr=_FakeHerdr(),  # type: ignore[arg-type]
            dispatcher_config=cfg,
            auto_dispatcher=_StubDispatcher(self.ledger),  # type: ignore[arg-type]
            proactive_config=ProactiveConfig(enabled=False),
            kube_watch_config=None,
            agy_watch_config=None,
            jev_watch_config=None,
            thinker_watch_config=None,
            async_slow_watchers=False,
        )
        res = ctrl_sync.tick_dispatcher()
        self.assertTrue(res["ok"])
        self.assertEqual(len(tick_calls), 1)

        called.clear()
        ctrl_async = FactoryController(
            ledger=self.ledger,
            herdr=_FakeHerdr(),  # type: ignore[arg-type]
            dispatcher_config=cfg,
            auto_dispatcher=_StubDispatcher(self.ledger),  # type: ignore[arg-type]
            proactive_config=ProactiveConfig(enabled=False),
            async_slow_watchers=True,
        )
        kicked = ctrl_async._maybe_kick_dispatcher_async()
        self.assertTrue(kicked)
        self.assertTrue(called.wait(timeout=3.0))

        self.ledger.upsert_dispatch_item(
            "demo:op-1",
            issue_id="op-1",
            repo="demo",
            status="paused_human_decision",
            human_decision_gate=True,
            now=100.0,
        )
        self.ledger.update_dispatch_item("demo:op-1", paused_at=100.0)
        alert, _ = self.ledger.open_alert(
            "HUMAN_DECISION required: demo:op-1",
            source="dispatcher_human_decision",
            issue_id="op-1",
            repo="demo",
            dedupe_key="dispatcher:human_decision:demo:op-1",
            now=100.0,
        )
        ctrl_sync.record_operator_decision(
            alert_id=alert.alert_id,
            decision="Proceed",
            notify_ceo=False,
        )
        updated = self.ledger.get_dispatch_item("demo:op-1")
        assert updated is not None
        self.assertTrue(updated.meta.get("human_decision_approved"))

        lane_op2 = _create_test_lane(
            self.ledger,
            lane_id="op-2",
            issue_id="op-2",
            repo_name="demo",
            repo_root="/tmp/demo",
            worktree_path="/tmp/wt-op-2",
            status="NEEDS_USER",
        )
        self.ledger.upsert_dispatch_item(
            "demo:op-2",
            issue_id="op-2",
            repo="demo",
            status="paused_human_decision",
            human_decision_gate=True,
            now=200.0,
        )
        self.ledger.update_dispatch_item("demo:op-2", lane_id=lane_op2.lane_id, paused_at=200.0)
        ctrl_sync.record_operator_decision(
            lane_id=lane_op2.lane_id,
            decision="Proceed without alert",
            ack_alert=False,
            notify_ceo=False,
        )
        updated2 = self.ledger.get_dispatch_item("demo:op-2")
        assert updated2 is not None
        self.assertTrue(updated2.meta.get("human_decision_approved"))

        with patch("lib.controller.run_remote_factory_json", return_value={"lane_id": "rem-42"}) as mock_rem:
            ctrl_real = FactoryController(
                ledger=self.ledger,
                herdr=_FakeHerdr(),  # type: ignore[arg-type]
                dispatcher_config=cfg,
                proactive_config=ProactiveConfig(enabled=False),
                kube_watch_config=None,
                agy_watch_config=None,
                jev_watch_config=None,
                thinker_watch_config=None,
                async_slow_watchers=False,
            )
            self.assertIsNotNone(ctrl_real.auto_dispatcher._remote_spawn_fn)
            r_spawn = ctrl_real.auto_dispatcher._remote_spawn_fn(  # type: ignore[misc]
                machine="w1",
                repo_path="w1:/srv/repo",
                repo="repo",
                issue_id="rem-42",
                title="Remote task",
                body="Details",
            )
            self.assertEqual(r_spawn["lane_id"], "rem-42")
            mock_rem.assert_called_once()
            args_called = mock_rem.call_args.args
            self.assertEqual(args_called[0], "w1")
            self.assertEqual(
                args_called[1],
                ["spawn", "--repo", "/srv/repo", "rem-42", "--no-focus", "--title", "Remote task", "--body", "Details"],
            )


if __name__ == "__main__":
    unittest.main()
