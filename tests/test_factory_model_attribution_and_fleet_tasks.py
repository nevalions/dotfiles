"""Tests for Slice 3: unobserved brain_model (A2), initial_builder_model attribution & generalized promotion (A6), and fleet agent_tasks sync (B4)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
PROMPTS_DIR = FACTORY_CFG / "prompts"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import factory_dir  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import (  # noqa: E402
    FleetConfig,
    RemoteHostSnapshot,
    _cache_entry_satisfies,
    _merge_fleet_cache_entry,
    build_local_snapshot,
    deserialize_remote_snapshot,
    merge_fleet_agent_tasks,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.hq_snapshot import build_hq_snapshot, collect_hq_snapshot  # noqa: E402
from lib.jev_questions import (  # noqa: E402
    FactoryJevRouter,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    MODEL_ORCHESTRATOR,
)
from lib.ledger import (  # noqa: E402
    AgentTaskRecord,
    FactoryLedger,
    LaneRecord,
    compute_agent_task_stats,
    compute_model_breakdown,
)
from lib.stats import compute_stats  # noqa: E402
from lib.telemetry import collect_lane_skill_usage, collect_lane_token_usage  # noqa: E402


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


class TestUnobservedBrainModelTelemetryA2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")
        self.empty_brain_dir = self.root / "brain"
        self.empty_brain_dir.mkdir()

    def test_collect_lane_token_usage_resolves_unobserved_brain_model_from_pipeline_meta(self) -> None:
        lane_fast = self.ledger.create_lane(
            lane_id="demo-fast",
            issue_id="demo-fast",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(self.root / "wt-fast"),
            branch="factory/demo-fast",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_BUILDER_FAST,
            pipeline_meta={"brain_model": MODEL_BRAIN_FAST},
        )
        lane_legacy = self.ledger.create_lane(
            lane_id="demo-legacy",
            issue_id="demo-legacy",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(self.root / "wt-legacy"),
            branch="factory/demo-legacy",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_BUILDER_DEFAULT,
            pipeline_meta={},
        )

        collect_lane_token_usage(self.ledger, lane_fast, herdr_agents=[], agy_brain_dir=self.empty_brain_dir)
        collect_lane_token_usage(self.ledger, lane_legacy, herdr_agents=[], agy_brain_dir=self.empty_brain_dir)

        fast_rows = {r.role: r for r in self.ledger.list_token_usage(lane_id="demo-fast")}
        self.assertEqual(fast_rows["brain"].status, "unobserved")
        self.assertEqual(fast_rows["brain"].model, MODEL_BRAIN_FAST)

        legacy_rows = {r.role: r for r in self.ledger.list_token_usage(lane_id="demo-legacy")}
        self.assertEqual(legacy_rows["brain"].status, "unobserved")
        self.assertEqual(legacy_rows["brain"].model, MODEL_BRAIN)

    def test_collect_lane_skill_usage_resolves_brain_primary_model_from_pipeline_meta(self) -> None:
        wt_path = self.root / "wt-brain-only"
        wt_path.mkdir()
        lane = self.ledger.create_lane(
            lane_id="demo-skill-brain",
            issue_id="demo-skill-brain",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(wt_path),
            branch="factory/demo-skill-brain",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_BUILDER_FAST,
            brain_pane="p-brain",
            pipeline_meta={"brain_model": MODEL_BRAIN_STANDARD},
        )
        sid = "11111111-2222-3333-4444-555555555555"
        tpath = self.empty_brain_dir / sid / ".system_generated/logs/transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        # Transcript with no explicit model on PLANNER_RESPONSE -> falls back to primary_model
        tpath.write_text(json.dumps({"type": "USER_INPUT", "text": str(wt_path)}) + "\n", encoding="utf-8")

        agents = [
            {"pane_id": "p-brain", "name": f"brain-{lane.lane_id}", "agent_session": {"kind": "id", "value": sid}}
        ]
        written = collect_lane_skill_usage(
            self.ledger,
            lane,
            herdr_agents=agents,
            agy_brain_dir=self.empty_brain_dir,
            force=True,
            skill_index_by_realpath={
                "/fake/beads/SKILL.md": {"skill_id": "beads", "skill_revision": "r1", "tier": "global"}
            },
        )
        self.assertEqual(written, 1)
        obs = self.ledger.list_skill_observations()
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0].role, "brain")
        self.assertEqual(obs[0].model, MODEL_BRAIN_STANDARD)
        totals = self.ledger.list_skill_attempt_totals()
        self.assertEqual(len(totals), 1)
        self.assertEqual(totals[0].role, "brain")
        self.assertEqual(totals[0].model, MODEL_BRAIN_STANDARD)


class TestModelAttributionAndPromotionA6(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "demo"
        self.wt_dir = self.root / "worktrees"
        _init_git_repo(self.repo)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")

    def test_spawn_records_initial_builder_model_and_generalized_promotion_preserves_it(self) -> None:
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(active_gates={"intake": False}),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        lane = ctl.spawn(self.repo, "issue-1", title="Test feature", worktree_base_dir=self.wt_dir)
        self.assertEqual(lane.builder_model, MODEL_BUILDER_DEFAULT)
        self.assertEqual(lane.pipeline_meta.get("initial_builder_model"), MODEL_BUILDER_DEFAULT)
        self.assertEqual(lane.initial_builder_model, MODEL_BUILDER_DEFAULT)

        fdir = factory_dir(lane.worktree_path)
        task_doc = json.loads((fdir / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_doc.get("initial_builder_model"), MODEL_BUILDER_DEFAULT)

        # Promote with a 3-tier builder ladder (fast -> default -> orchestrator)
        with mock.patch("lib.jev_questions.BUILDER_TIER_LADDER", ("tier-fast", "tier-mid", "tier-top")):
            lane_mid_init = self.ledger.update_lane(
                lane.lane_id,
                builder_model="tier-fast",
                pipeline_meta={**(lane.pipeline_meta or {}), "initial_builder_model": "tier-fast"},
            )
            # Step 1: tier-fast -> tier-mid
            up1, b_up1, _ = ctl._maybe_upgrade_downgraded_models(lane_mid_init, fdir=fdir, repair_round=1)
            self.assertTrue(b_up1)
            self.assertEqual(up1.builder_model, "tier-mid")
            self.assertEqual(up1.pipeline_meta.get("initial_builder_model"), "tier-fast")

            # Step 2: tier-mid -> tier-top (previously blocked by `old_builder == MODEL_BUILDER_FAST`)
            up2, b_up2, _ = ctl._maybe_upgrade_downgraded_models(up1, fdir=fdir, repair_round=2)
            self.assertTrue(b_up2)
            self.assertEqual(up2.builder_model, "tier-top")
            self.assertEqual(up2.pipeline_meta.get("initial_builder_model"), "tier-fast")

            # Step 3: tier-top -> tier-top (no-op)
            up3, b_up3, _ = ctl._maybe_upgrade_downgraded_models(up2, fdir=fdir, repair_round=3)
            self.assertFalse(b_up3)
            self.assertEqual(up3.builder_model, "tier-top")
            self.assertEqual(up3.pipeline_meta.get("initial_builder_model"), "tier-fast")

    def test_legacy_lane_upgrade_snapshots_initial_builder_model_before_mutating(self) -> None:
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(active_gates={"intake": False}),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        wt = self.root / "wt-legacy"
        wt.mkdir()
        fdir = factory_dir(wt)
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "task.json").write_text(json.dumps({"builder_model": MODEL_BUILDER_DEFAULT}), encoding="utf-8")
        legacy = self.ledger.create_lane(
            lane_id="legacy-up",
            issue_id="legacy-up",
            repo_root=str(self.repo),
            repo_name="demo",
            worktree_path=str(wt),
            branch="factory/legacy-up",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_BUILDER_DEFAULT,
            pipeline_meta={},
        )
        upgraded, b_up, _ = ctl._maybe_upgrade_downgraded_models(legacy, fdir=fdir, repair_round=1)
        self.assertTrue(b_up)
        self.assertEqual(upgraded.builder_model, MODEL_ORCHESTRATOR)
        self.assertEqual(upgraded.pipeline_meta.get("initial_builder_model"), MODEL_BUILDER_DEFAULT)
        self.assertEqual(upgraded.initial_builder_model, MODEL_BUILDER_DEFAULT)

    def test_compute_model_breakdown_attributes_to_initial_model_and_tracks_rescues(self) -> None:
        now = 10_000.0
        l_upgraded = self.ledger.create_lane(
            lane_id="l-up",
            issue_id="l-up",
            repo_root="/tmp/demo",
            repo_name="demo",
            worktree_path="/tmp/wt/l-up",
            branch="factory/l-up",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_ORCHESTRATOR,
            pipeline_meta={"initial_builder_model": MODEL_BUILDER_FAST},
        )
        l_upgraded = self.ledger.update_lane(
            l_upgraded.lane_id,
            stage="done",
            status="DONE",
            first_pass_accept=0,
            repair_rounds=2,
            completed_at=l_upgraded.created_at + 200.0,
        )
        l_direct_top = self.ledger.create_lane(
            lane_id="l-top",
            issue_id="l-top",
            repo_root="/tmp/demo",
            repo_name="demo",
            worktree_path="/tmp/wt/l-top",
            branch="factory/l-top",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model=MODEL_ORCHESTRATOR,
            pipeline_meta={"initial_builder_model": MODEL_ORCHESTRATOR},
        )
        l_direct_top = self.ledger.update_lane(
            l_direct_top.lane_id,
            stage="done",
            status="DONE",
            first_pass_accept=1,
            repair_rounds=0,
            completed_at=l_direct_top.created_at + 100.0,
        )
        l_legacy = self.ledger.create_lane(
            lane_id="l-leg",
            issue_id="l-leg",
            repo_root="/tmp/demo",
            repo_name="demo",
            worktree_path="/tmp/wt/l-leg",
            branch="factory/l-leg",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="legacy-model",
            pipeline_meta={},
        )
        l_legacy = self.ledger.update_lane(
            l_legacy.lane_id,
            stage="done",
            status="DONE",
            first_pass_accept=1,
            repair_rounds=0,
            completed_at=l_legacy.created_at + 80.0,
        )

        rows = compute_model_breakdown([l_upgraded, l_direct_top, l_legacy])
        by_key = {r["key"]: r for r in rows}

        # Upgraded lane attributed to MODEL_BUILDER_FAST, NOT MODEL_ORCHESTRATOR
        fast = by_key[MODEL_BUILDER_FAST]
        self.assertEqual(fast["total_lanes"], 1)
        self.assertEqual(fast["first_pass_rate"], 0.0)
        self.assertEqual(fast["avg_repair_rounds"], 2.0)
        self.assertEqual(fast["upgraded_lanes"], 1)
        self.assertEqual(fast["upgraded_to"], {MODEL_ORCHESTRATOR: 1})
        self.assertEqual(fast["rescued_lanes"], 0)

        # MODEL_ORCHESTRATOR keeps its 100% first-pass rate and gets rescue credit
        top = by_key[MODEL_ORCHESTRATOR]
        self.assertEqual(top["total_lanes"], 1)
        self.assertEqual(top["first_pass_rate"], 1.0)
        self.assertEqual(top["avg_repair_rounds"], 0.0)
        self.assertEqual(top["upgraded_lanes"], 0)
        self.assertEqual(top["upgraded_to"], {})
        self.assertEqual(top["rescued_lanes"], 1)
        self.assertEqual(top["rescued_completed_lanes"], 1)

        # Legacy lane without initial_builder_model falls back to builder_model
        leg = by_key["legacy-model"]
        self.assertEqual(leg["total_lanes"], 1)
        self.assertEqual(leg["first_pass_rate"], 1.0)

        # build_hq_snapshot also produces initial-model breakdown directly from compute_stats
        stats = compute_stats(self.ledger, include_jev=False)
        snap = build_hq_snapshot(
            beads_snapshot={},
            lanes=[l_upgraded, l_direct_top, l_legacy],
            releases=[],
            events=[],
            alerts=[],
            stats_report=stats,
            now=now,
        )
        snap_models = {r["key"]: r for r in snap["stats"]["model_breakdown"]}
        self.assertEqual(snap_models[MODEL_BUILDER_FAST]["avg_repair_rounds"], 2.0)
        self.assertEqual(snap_models[MODEL_ORCHESTRATOR]["first_pass_rate"], 1.0)
        self.assertEqual(snap_models[MODEL_ORCHESTRATOR]["rescued_lanes"], 1)


class TestFleetAgentTasksSyncB4(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_build_deserialize_cache_and_merge_fleet_agent_tasks(self) -> None:
        worker_ledger = FactoryLedger(db_path=self.root / "worker.db")
        master_ledger = FactoryLedger(db_path=self.root / "master.db")

        t_w1 = worker_ledger.start_agent_task(
            lane_id="w-lane-1",
            role="build",
            stage="implement",
            action="implement",
            model=MODEL_BUILDER_FAST,
            pane_id="p-build",
            started_at=1000.0,
        )
        worker_ledger.finish_agent_task(t_w1.id, status="completed", outcome="ok", ended_at=1040.0)
        t_w2 = worker_ledger.start_agent_task(
            lane_id="w-lane-1",
            role="brain",
            stage="review",
            action="review",
            model=MODEL_BRAIN,
            pane_id="p-brain",
            started_at=1050.0,
        )
        worker_ledger.finish_agent_task(t_w2.id, status="blocked", outcome="needs_user", ended_at=1110.0)

        t_m1 = master_ledger.start_agent_task(
            lane_id="m-lane-1",
            role="build",
            stage="implement",
            action="implement",
            model=MODEL_BUILDER_FAST,
            pane_id="mp-build",
            started_at=1010.0,
        )
        master_ledger.finish_agent_task(t_m1.id, status="completed", outcome="ok", ended_at=1090.0)

        cfg = FleetConfig(role="worker", host_name="archlinux")
        raw_snap = build_local_snapshot(worker_ledger, cfg=cfg, include_beads=False, now=1200.0)
        self.assertIn("agent_tasks", raw_snap)
        self.assertEqual(len(raw_snap["agent_tasks"]), 2)

        raw_no_tok = build_local_snapshot(worker_ledger, cfg=cfg, include_beads=False, include_tokens=False, now=1200.0)
        self.assertEqual(raw_no_tok["agent_tasks"], [])

        # Cache merge preserves cached agent_tasks across a --no-stats refresh
        entry_full = _merge_fleet_cache_entry(
            None,
            raw_snap,
            now_ts=1200.0,
            include_beads=False,
            include_labeled=False,
            include_tokens=True,
            include_skills=False,
            active_only_lanes=False,
        )
        entry_after_core = _merge_fleet_cache_entry(
            entry_full,
            raw_no_tok,
            now_ts=1205.0,
            include_beads=False,
            include_labeled=False,
            include_tokens=False,
            include_skills=False,
            active_only_lanes=False,
        )
        sat = _cache_entry_satisfies(
            entry_after_core,
            now_ts=1206.0,
            max_cache_age_s=30.0,
            beads_cache_age_s=60.0,
            tokens_cache_age_s=60.0,
            skills_cache_age_s=60.0,
            include_beads=False,
            include_labeled=False,
            include_tokens=True,
            include_skills=False,
            active_only_lanes=False,
        )
        assert sat is not None
        self.assertEqual(len(sat["agent_tasks"]), 2)

        remote = deserialize_remote_snapshot("archlinux", raw_snap)
        self.assertEqual(len(remote.agent_tasks), 2)
        self.assertEqual(remote.agent_tasks[0].lane_id, "archlinux:w-lane-1")
        self.assertEqual(remote.agent_tasks[0].pane_id, "archlinux:p-build")
        self.assertEqual(remote.agent_tasks[0].machine, "archlinux")
        self.assertEqual(remote.summary_dict()["agent_tasks_total"], 2)

        # Older remote snapshot without agent_tasks key deserializes cleanly
        legacy_payload = dict(raw_snap)
        legacy_payload.pop("agent_tasks")
        remote_legacy = deserialize_remote_snapshot("old-worker", legacy_payload)
        self.assertEqual(remote_legacy.agent_tasks, [])
        self.assertEqual(remote_legacy.summary_dict()["agent_tasks_total"], 0)

        # Offline worker tasks are ignored in merge_fleet_agent_tasks
        offline = RemoteHostSnapshot(
            machine="down-node",
            state="offline",
            ok=False,
            agent_tasks=[
                AgentTaskRecord(
                    id=99,
                    lane_id="down-node:x",
                    role="build",
                    stage="implement",
                    action="implement",
                    attempt=1,
                    model=MODEL_BUILDER_FAST,
                    pane_id=None,
                    status="failed",
                    outcome=None,
                    started_at=1020.0,
                    ended_at=1030.0,
                    meta={},
                    machine="down-node",
                )
            ],
        )

        merged = merge_fleet_agent_tasks(master_ledger.list_agent_tasks(), [remote, remote_legacy, offline])
        self.assertEqual(merged["total"], 3)
        self.assertEqual(merged["by_status"], {"completed": 2, "blocked": 1})
        build_group = merged["by_role_model"][f"build:{MODEL_BUILDER_FAST}"]
        self.assertEqual(build_group["total"], 2)
        self.assertEqual(build_group["completed"], 2)
        self.assertEqual(build_group["completion_rate"], 1.0)
        # Median of [40.0, 80.0] = 60.0
        self.assertEqual(build_group["median_duration_seconds"], 60.0)

        # since filter applies across local + remote
        since_merged = merge_fleet_agent_tasks(master_ledger.list_agent_tasks(), [remote], since=1045.0)
        self.assertEqual(since_merged["total"], 1)
        self.assertEqual(since_merged["by_status"], {"blocked": 1})

        # Ledger record_token_usage delegates cleanly to upsert_token_usage
        rec = master_ledger.record_token_usage(
            scope="stage2_analyze",
            runtime="agy",
            role="thinker_stage2",
            model=MODEL_BRAIN_STANDARD,
            session_id="conv-test",
            input_tokens=100,
            output_tokens=25,
            api_calls=1,
            source="agy_stream_json",
        )
        self.assertEqual(rec.scope, "stage2_analyze")
        self.assertEqual(rec.input_tokens, 100)
        self.assertEqual(len(master_ledger.list_token_usage(scope="stage2_analyze")), 1)


if __name__ == "__main__":
    unittest.main()
