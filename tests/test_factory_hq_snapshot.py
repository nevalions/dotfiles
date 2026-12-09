"""Tests for the factory-hq JSON snapshot consumed by the herdr-app `factory-hq` mod."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.beads import BeadIssue  # noqa: E402
from lib.fleet import RemoteHostSnapshot  # noqa: E402
from lib.hq_snapshot import DESCRIPTION_LIMIT, build_hq_snapshot, collect_hq_snapshot  # noqa: E402
from lib.ledger import (  # noqa: E402
    AlertRecord,
    EventRecord,
    FactoryLedger,
    LaneRecord,
    ProactiveProposalRecord,
    ReleaseRecord,
    SkillAttemptTotalRecord,
    SkillEvaluationRecord,
    SkillObservationRecord,
    TokenUsageRecord,
)
from lib.progress import ProgressSnapshot  # noqa: E402
from lib.skills_report import compute_skills_report  # noqa: E402
from lib.stats import compute_stats  # noqa: E402

NOW = 10_000.0


def _lane(lane_id: str, *, stage: str = "implement", status: str = "RUN", updated_at: float = NOW - 60, blocker: str | None = None) -> LaneRecord:
    return LaneRecord(
        lane_id=lane_id,
        issue_id=lane_id,
        repo_root="/tmp/demo",
        repo_name="demo",
        worktree_path=f"/tmp/wt/{lane_id}",
        branch=f"factory/{lane_id}",
        base_branch="main",
        base_sha="abc123",
        delivery_mode="deliver",
        delivery_style="pr_ci",
        lane_count=2,
        builder_model="model-x",
        workspace_id="w1",
        orch_pane=None,
        brain_pane="p2",
        build_pane="p3",
        pi_run_id=None,
        stage=stage,
        status=status,
        repair_rounds=1,
        finding_counts={"KEY-1": 1},
        ceo_wakes=0,
        human_escalations=0,
        jev_overrides=0,
        first_pass_accept=None,
        last_candidate_sha=None,
        last_ceo_wake_key=None,
        blocker_summary=blocker,
        created_at=NOW - 3600,
        updated_at=updated_at,
        completed_at=None,
    )


def _release(release_id: str, status: str) -> ReleaseRecord:
    return ReleaseRecord(
        release_id=release_id,
        lane_id="demo-1",
        issue_id="demo-1",
        repo_root="/tmp/demo",
        repo_name="demo",
        repo_slug="me/demo",
        base_branch="main",
        commit_sha="1234567890abcdef",
        pr_number=None,
        pr_url=None,
        tag="v1",
        status=status,
        ci_state="success",
        ci_checks={},
        failed_checks=[],
        risk_flags=[],
        stages=[{"name": "bay", "cluster": "bay"}],
        current_stage_idx=0,
        deploy_mode="manual",
        deploy_pid=None,
        deploy_log_path=None,
        kube_pr_number=None,
        kube_pr_url=None,
        kube_merge_sha=None,
        previous_pins={},
        rollback_cmd=None,
        rollout_detail="ready",
        last_notified_key=None,
        error_summary=None,
        created_at=NOW - 500,
        updated_at=NOW - 100,
        completed_at=None,
    )


class BuildHqSnapshotTests(unittest.TestCase):
    def _build(self, **overrides):
        kwargs = dict(
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 1,
                "status_counts": {"open": 2, "in_progress": 1},
                "errors": {},
                "issues": [
                    BeadIssue(id="demo-9", title="Ready", status="open", priority=1, description="x" * (DESCRIPTION_LIMIT + 50), repo="demo"),
                    BeadIssue(id="demo-1", title="Busy", status="in_progress", repo="demo"),
                ],
            },
            lanes=[_lane("demo-1"), _lane("demo-2", stage="done", status="CLEANED", updated_at=NOW - 30)],
            releases=[_release("rel-1", "await_deploy_approval"), _release("rel-2", "deployed")],
            events=[EventRecord(id=1, lane_id="demo-1", kind="stage_transition", payload={"from_stage": "plan", "to_stage": "implement"}, created_at=NOW - 10)],
            alerts=[AlertRecord(alert_id="al-1", lane_id=None, source="ceo", title="Need you", body="approve", sound=None, status="open", created_at=NOW - 5, updated_at=NOW - 5)],
            stats_report={
                "summary": {"total_lanes": 2, "completed_lanes": 1, "completion_rate": 0.5, "first_pass": {"rate": 0.5}, "escalations": {"ceo_wakes": 3, "human_escalations": 1}},
                "timeseries": {"tokens_over_time": [{"total_tokens": 100, "cost_usd": 0.5}, {"total_tokens": 50, "cost_usd": None}]},
                "failures": {"failure_rate": 0.0},
                "breakdowns": {"huge": True},
            },
            progress={"demo-1": ProgressSnapshot(source="file", kind="ansible", updated_at=NOW, completed=2, total=4)},
            agent_statuses={"p3": "working"},
            ceo_blocked=True,
            ceo_detail="approve deploy",
            now=NOW,
        )
        kwargs.update(overrides)
        return build_hq_snapshot(**kwargs)

    def test_snapshot_is_json_serializable_and_covers_every_tab(self) -> None:
        snap = self._build()
        json.dumps(snap)
        for key in ("kpis", "attention", "pipeline", "lanes", "releases", "beads", "events", "alerts", "stats", "skills", "ceo"):
            self.assertIn(key, snap)
        self.assertEqual(snap["schema"], 1)
        self.assertNotIn("breakdowns", snap["stats"])

    def test_kpis_aggregate_lanes_beads_tokens_and_alerts(self) -> None:
        k = self._build()["kpis"]
        self.assertEqual(k["active_lanes"], 1)
        self.assertEqual(k["open_beads"], 2)
        self.assertEqual(k["in_progress_beads"], 1)
        self.assertEqual(k["open_alerts"], 1)
        self.assertEqual(k["tokens_total"], 150)
        self.assertAlmostEqual(k["cost_usd"], 0.5)
        self.assertEqual(k["human_escalations"], 1)

    def test_attention_lists_ceo_alert_and_deploy_approval(self) -> None:
        snap = self._build()
        kinds = [a["kind"] for a in snap["attention"]]
        self.assertIn("ceo", kinds)
        self.assertIn("alert", kinds)
        self.assertIn("release", kinds)
        self.assertTrue(snap["ceo"]["blocked"])

    def test_lanes_carry_progress_pane_status_and_active_first(self) -> None:
        lanes = self._build()["lanes"]
        self.assertEqual([ln["lane_id"] for ln in lanes], ["demo-1", "demo-2"])
        self.assertTrue(lanes[0]["active"])
        self.assertFalse(lanes[1]["active"])
        self.assertEqual(lanes[0]["progress"]["completed"], 2)
        self.assertIn("count_label", lanes[0]["progress"])
        self.assertIn({"role": "build", "status": "working"}, lanes[0]["panes"])
        self.assertEqual(self._build()["pipeline"]["occupancy"]["implement"], 1)

    def test_events_are_newest_first_with_summary_text(self) -> None:
        ev = self._build()["events"][0]
        self.assertEqual(ev["kind"], "stage_transition")
        self.assertIn("plan", ev["text"])

    def test_bead_descriptions_are_truncated(self) -> None:
        issues = self._build()["beads"]["issues"]
        self.assertEqual(len(issues[0]["description"]), DESCRIPTION_LIMIT)
        self.assertTrue(issues[0]["description"].endswith("\u2026"))

    def test_missing_stats_yield_null_stats_and_zero_kpis(self) -> None:
        snap = self._build(stats_report=None, skills_report=None)
        self.assertIsNone(snap["stats"])
        self.assertIsNone(snap["skills"])
        self.assertEqual(snap["kpis"]["tokens_total"], 0)


class CollectHqSnapshotTests(unittest.TestCase):
    def test_source_failures_are_recorded_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")

            def _boom():
                raise RuntimeError("bd missing")

            snap = collect_hq_snapshot(
                beads_fn=_boom,
                ledger=ledger,
                stats_fn=lambda _since: (_ for _ in ()).throw(ValueError("stats down")),
                agents_fn=lambda: ({}, False, ""),
            )
        self.assertIn("beads", snap["errors"])
        self.assertIn("stats", snap["errors"])
        self.assertEqual(snap["lanes"], [])
        json.dumps(snap)

    def test_cli_prints_snapshot_for_empty_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "norepo"
            repo.mkdir()
            env = {**os.environ, "HOME": tmp, "XDG_STATE_HOME": str(Path(tmp) / "state")}
            proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(Path(tmp) / "state.db"), "hq-snapshot", "--repo", str(repo), "--no-agents", "--no-skills"],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        snap = json.loads(proc.stdout)
        self.assertEqual(snap["schema"], 1)
        self.assertIsNone(snap["skills"])
        self.assertEqual(snap["kpis"]["active_lanes"], 0)

    def test_collect_hq_snapshot_merges_fleet_lanes_beads_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "master.db")
            remote_active = _lane("archlinux:ansible-bfrp", stage="deliver", status="RUN", updated_at=NOW - 30)
            remote_done = _lane("archlinux:kube-8gdo", stage="done", status="CLEANED", updated_at=NOW - 90)
            remote_tok = TokenUsageRecord(
                id=7,
                lane_id="archlinux:ansible-bfrp",
                scope="lane_agent",
                runtime="agy",
                role="build",
                model="gemini-4-hydrogen-medium",
                session_id="sess-remote-1",
                status="observed",
                input_tokens=1200,
                cache_read_tokens=300,
                cache_write_tokens=0,
                output_tokens=450,
                reasoning_tokens=100,
                api_calls=3,
                cost_usd=0.05,
                source="agy_transcript",
                recorded_at=NOW - 20,
                machine="archlinux",
            )
            remote_jev = TokenUsageRecord(
                id=8,
                lane_id="",
                scope="jev_gate",
                runtime="jev",
                role="jev:intake",
                model="jev-1",
                session_id="",
                status="observed",
                input_tokens=80,
                cache_read_tokens=0,
                cache_write_tokens=0,
                output_tokens=0,
                reasoning_tokens=0,
                api_calls=1,
                cost_usd=0.01,
                source="jev_jsonl",
                recorded_at=NOW - 15,
                machine="archlinux",
            )
            remote_snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                host_name="archlinux",
                ts=NOW,
                lanes=[remote_active, remote_done],
                releases=[_release("archlinux:rel-1", "await_deploy_approval")],
                open_alerts=[AlertRecord(alert_id="archlinux:al-1", lane_id=None, source="remote", title="[archlinux] Need check", body="", sound=None, status="open", created_at=NOW - 10, updated_at=NOW - 10, machine="archlinux")],
                token_usage=[remote_tok, remote_jev],
                beads_snapshot={
                    "repos_scanned": 2,
                    "repos_with_beads": 1,
                    "repo_paths": ["archlinux:/home/linroot/ansible"],
                    "status_counts": {"open": 3},
                    "errors": {},
                    "issues": [BeadIssue(id="ansible-1", title="Remote task", status="open", priority=1, repo="archlinux/ansible", repo_path="archlinux:/home/linroot/ansible", machine="archlinux")],
                },
                progress={"archlinux:ansible-bfrp": ProgressSnapshot(source="file", kind="ansible", updated_at=NOW, completed=2, total=4)},
            )
            ledger.enqueue_wiki_delta(
                "demo-1:abcdef",
                {"title": "Demo", "summary": "Summary"},
                lane_id="demo-1",
                status="pending",
            )
            snap = collect_hq_snapshot(
                beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "repo_paths": [], "status_counts": {}, "errors": {}, "issues": []},
                ledger=ledger,
                stats_with_fleet_fn=lambda since_ts, extra_lanes, extra_tokens: compute_stats(
                    ledger,
                    since=since_ts,
                    include_jev=False,
                    extra_lanes=extra_lanes,
                    extra_token_usage=extra_tokens,
                ),
                agents_fn=lambda: ({}, False, ""),
                fleet_snapshots_fn=lambda: [remote_snap],
                wiki_hub_fn=lambda: {"exists": True, "is_git_repo": True, "mode": "queue"},
            )
        self.assertEqual(snap["kpis"]["active_lanes"], 1)
        self.assertEqual(snap["kpis"]["total_lanes"], 2)
        self.assertEqual(snap["kpis"]["completed_lanes"], 1)
        self.assertEqual(snap["kpis"]["open_beads"], 3)
        self.assertEqual(snap["kpis"]["tokens_total"], 2030)
        self.assertAlmostEqual(snap["kpis"]["cost_usd"], 0.06)
        self.assertEqual(snap["fleet"][0]["tokens_total"], 2030)
        self.assertEqual(len(snap["stats"]["tokens"]["by_scope"]["lane_agent"]["by_model"]), 1)
        self.assertEqual(len(snap["stats"]["tokens"]["by_scope"]["jev_gate"]["by_model"]), 1)
        self.assertEqual(len(snap["lanes"]), 2)
        self.assertEqual(len(snap["fleet"]), 1)
        self.assertEqual(snap["fleet"][0]["machine"], "archlinux")
        self.assertEqual(snap["lanes"][0]["progress"]["completed"], 2)
        self.assertEqual(snap["wiki_queue"]["pending"], 1)
        self.assertEqual(snap["wiki_hub"]["mode"], "queue")

    def test_proactive_proposals_surface_in_attention_unless_covered_by_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "snap.db")
            ledger.upsert_proactive_proposal(
                dedupe_key="demo:demo-9",
                issue_id="demo-9",
                title="Pending proposal only",
                priority=2,
                repo="demo",
                repo_path="/r/demo",
                now=NOW - 120,
            )
            al, _ = ledger.open_alert(
                "[proactive] Escalated demo-10",
                body="Bead: demo-10 (demo)\nEscalated",
                source="proactive_timeout",
                issue_id="demo-10",
                repo="demo",
                repo_path="/r/demo",
                dedupe_key="demo:demo-10",
                now=NOW - 60,
            )
            ledger.upsert_proactive_proposal(
                dedupe_key="demo:demo-10",
                issue_id="demo-10",
                title="Escalated proposal",
                priority=1,
                repo="demo",
                repo_path="/r/demo",
                alert_id=al.alert_id,
                now=NOW - 300,
            )
            snap = collect_hq_snapshot(
                beads_fn=lambda: {"repos_scanned": 1, "repos_with_beads": 1, "repo_paths": ["/r/demo"], "status_counts": {}, "errors": {}, "issues": []},
                ledger=ledger,
                agents_fn=lambda: ({}, False, ""),
                proactive_fn=lambda _snaps: {"enabled": True, "paused": False, "mode": "propose_and_labeled"},
            )
        att_by_id = {a["target_id"]: a for a in snap["attention"]}
        self.assertIn("demo-9", att_by_id)
        self.assertEqual(att_by_id["demo-9"]["kind"], "proactive")
        self.assertNotIn("demo-10", att_by_id, "already surfaced via open alert")
        self.assertIn(al.alert_id, att_by_id)
        self.assertEqual(snap["proactive"]["pending_proposals"], 2)
        self.assertEqual(len(snap["proactive_proposals"]), 2)

    def test_collect_hq_snapshot_merges_fleet_skills_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "skills-master.db")
            remote_snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                host_name="archlinux",
                ts=NOW,
                skill_observations=[
                    SkillObservationRecord(
                        id=1,
                        task_hash="archlinux:t1",
                        run_id="archlinux:r1",
                        attempt_id="archlinux:a1",
                        retry_round=0,
                        source="live",
                        runtime="agy",
                        role="build",
                        model="gemini-4-hydrogen-medium",
                        effort="",
                        session_hash="s1",
                        parent_session_hash="",
                        skill_id="beads",
                        skill_revision="rev1",
                        skill_tier="global",
                        evidence_kind="loaded",
                        measurement_status="observed",
                        read_count=2,
                        outcome="pass",
                        elapsed_ms=1000,
                        tool_calls=4,
                        input_tokens=150,
                        cache_read_tokens=50,
                        cache_write_tokens=0,
                        output_tokens=40,
                        reasoning_tokens=0,
                        recorded_at=NOW - 10,
                    )
                ],
                skill_attempt_totals=[
                    SkillAttemptTotalRecord(
                        attempt_id="archlinux:a1",
                        task_hash="archlinux:t1",
                        run_id="archlinux:r1",
                        retry_round=0,
                        source="live",
                        runtime="agy",
                        role="build",
                        model="gemini-4-hydrogen-medium",
                        effort="",
                        measurement_status="observed",
                        outcome="pass",
                        elapsed_ms=1000,
                        tool_calls=4,
                        input_tokens=150,
                        cache_read_tokens=50,
                        cache_write_tokens=0,
                        output_tokens=40,
                        reasoning_tokens=0,
                        recorded_at=NOW - 10,
                    )
                ],
                skill_evaluations=[
                    SkillEvaluationRecord(
                        eval_id="archlinux:e1",
                        tier=1,
                        source="eval",
                        skill_id="beads",
                        skill_revision="rev1",
                        peer_skill_id="",
                        peer_skill_revision="",
                        runtime="offline",
                        model="",
                        effort="",
                        method="static",
                        status="ok",
                        blocked_reason="",
                        verdict="pass",
                        sample_size=1,
                        pass_delta_pp=None,
                        median_elapsed_delta_ms=None,
                        median_token_delta=None,
                        disagreement_count=0,
                        expected_loads=0,
                        missed_loads=0,
                        unexpected_loads=0,
                        explicit_loads=0,
                        deterministic_pass=True,
                        rubric_verdict="",
                        metrics={"finding_codes": []},
                        recorded_at=NOW - 5,
                    )
                ],
            )
            snap = collect_hq_snapshot(
                beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "repo_paths": [], "status_counts": {}, "errors": {}, "issues": []},
                ledger=ledger,
                skills_with_fleet_fn=lambda since_ts, ex_obs, ex_tot, ex_ev: compute_skills_report(
                    ledger,
                    since=since_ts,
                    extra_skill_observations=ex_obs,
                    extra_skill_attempt_totals=ex_tot,
                    extra_skill_evaluations=ex_ev,
                ),
                fleet_snapshots_fn=lambda: [remote_snap],
            )
        self.assertEqual(snap["skills"]["totals"]["distinct_attempts"], 1)
        self.assertEqual(snap["skills"]["skills"][0]["skill_id"], "beads")
        self.assertEqual(snap["skills"]["skills"][0]["observed_loads"], 1)
        self.assertEqual(snap["skills"]["skills"][0]["tier1"]["status"], "ok")

    def test_snapshot_includes_status_meta_lane_summary_and_is_stalled(self) -> None:
        from dataclasses import replace
        from lib.progress import ProgressSnapshot

        now = 1_700_000_500.0
        lanes = [
            _lane("lane-attn", status="NEEDS_USER", stage="review", updated_at=now - 20),
            replace(_lane("lane-work", status="RUN", stage="implement", updated_at=now - 10), orch_pane="p1"),
            _lane("lane-stall", status="RUN", stage="implement", updated_at=now - 600),
            _lane("lane-ready", status="DONE", stage="done", updated_at=now - 5),
        ]
        prog_stall = ProgressSnapshot(
            source="progress_json",
            kind="rolling",
            updated_at=now - 300.0,
            heartbeat_ttl_s=120.0,
            phase="upgrade",
            current_target="host-a",
            completed=1,
            total=4,
            failed=0,
        )
        snap = build_hq_snapshot(
            beads_snapshot={"repos_scanned": 0, "repos_with_beads": 0, "status_counts": {}, "errors": {}, "issues": []},
            lanes=lanes,
            releases=[],
            events=[],
            alerts=[],
            stats_report=None,
            progress={"lane-stall": prog_stall},
            agent_statuses={"p1": "working"},
            now=now,
        )
        self.assertEqual(snap["lane_summary"]["attention"], 1)
        self.assertEqual(snap["lane_summary"]["waiting"], 1)
        self.assertEqual(snap["lane_summary"]["working"], 1)
        self.assertEqual(snap["lane_summary"]["ready"], 1)
        by_id = {ln["lane_id"]: ln for ln in snap["lanes"]}
        self.assertEqual(by_id["lane-attn"]["status_meta"]["label"], "Needs you")
        self.assertEqual(by_id["lane-work"]["status_meta"]["label"], "Working")
        self.assertEqual(by_id["lane-stall"]["status_meta"]["label"], "Stalled")
        self.assertTrue(by_id["lane-stall"]["progress"]["is_stalled"])
        self.assertEqual(by_id["lane-ready"]["status_meta"]["label"], "Ready")


if __name__ == "__main__":
    unittest.main()
