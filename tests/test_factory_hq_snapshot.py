"""Tests for the factory-hq JSON snapshot consumed by the herdr-app `factory-hq` mod."""

from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.beads import BeadIssue  # noqa: E402
from lib.fleet import FleetConfig, RemoteHostSnapshot  # noqa: E402
from lib.hq_snapshot import DESCRIPTION_LIMIT, build_config_snapshot, build_hq_snapshot, collect_hq_snapshot  # noqa: E402
from lib.ledger import (  # noqa: E402
    AgentTaskRecord,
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
from lib.proactive import ProactiveConfig  # noqa: E402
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
                "breakdowns": {"huge": True, "model": [{"key": "gemini-helium-high", "total_lanes": 2}]},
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
        self.assertEqual(snap["stats"]["model_breakdown"], [{"key": "gemini-helium-high", "total_lanes": 2}])
        self.assertIn("autospawn_repos", snap)

    def test_autospawn_repos_reflects_proactive_toggles_priority_and_counts(self) -> None:
        snap = self._build(
            beads_snapshot={
                "repos_scanned": 3,
                "repos_with_beads": 3,
                "repo_paths": ["/r/demo", "/r/kube-lvl47", "worker1:/r/dotfiles"],
                "status_counts": {"open": 3},
                "errors": {},
                "issues": [
                    BeadIssue(id="k-1", title="Urgent", status="open", priority=0, repo="kube-lvl47", repo_path="/r/kube-lvl47"),
                    BeadIssue(id="d-1", title="Normal", status="open", priority=2, repo="worker1/dotfiles", repo_path="worker1:/r/dotfiles", machine="worker1"),
                    BeadIssue(id="m-1", title="Demo", status="open", priority=1, repo="demo", repo_path="/r/demo"),
                ],
            },
            proactive_summary={
                "enabled": True,
                "paused": False,
                "mode": "propose_and_labeled",
                "allow_repos": [],
                "disabled_repos": ["demo"],
                "repo_priority": ["kube-lvl47", "dotfiles"],
                "master_allow_repos": [],
            },
        )
        repos = snap["autospawn_repos"]
        self.assertEqual([r["repo"] for r in repos], ["kube-lvl47", "dotfiles", "demo"])
        self.assertEqual(repos[0]["priority_rank"], 1)
        self.assertEqual(repos[0]["p0_beads"], 1)
        self.assertTrue(repos[0]["enabled"])
        self.assertEqual(repos[1]["priority_rank"], 2)
        self.assertIn("worker1", repos[1]["machines"])
        self.assertFalse(repos[2]["enabled"])
        self.assertTrue(repos[2]["disabled"])
        self.assertEqual(repos[2]["active_lanes"], 1)

    def test_build_config_snapshot_unifies_master_workers_proactive_kube_watch_and_gates(self) -> None:
        from lib.fleet import FleetConfig
        from lib.hq_snapshot import build_config_snapshot
        from lib.kube_watch import KubeWatchConfig
        from lib.proactive import ProactiveConfig
        from lib.releases import ReleasesConfig

        pcfg = ProactiveConfig(
            enabled=True,
            paused=False,
            mode="propose_and_labeled",
            auto_spawn_work=True,
            auto_spawn_work_max_priority=2,
            master_max_auto_lanes=2,
            master_max_work_lanes=1,
            worker_max_auto_lanes=1,
            worker_auto_lanes={"archlinux": 3},
            worker_work_lanes={"archlinux": 2},
        )
        fcfg = FleetConfig(role="master", host_name="bay-claw", machines=("archlinux", "asus-nix"), max_lanes=2)
        kw = KubeWatchConfig(enabled=True, paused=False, mode="propose_and_renovate", watch_cves=True)
        rcfg = ReleasesConfig(auto_deploy_dev=True, auto_deploy_prod=False, bypass_risk_gates=False)
        cfg_snap = build_config_snapshot(
            proactive_cfg=pcfg,
            fleet_cfg=fcfg,
            kube_watch_cfg=kw,
            releases_cfg=rcfg,
            gates={"intake": True, "escalation": False},
            fleet_hosts=[{"machine": "archlinux", "role": "worker", "ok": True, "state": "connected", "active_lanes": 1, "held_lanes": 2, "max_lanes": 4, "max_held_lanes": 4}],
        )
        snap = self._build(config_summary=cfg_snap)
        self.assertIsNotNone(snap["config"])
        hosts = {h["host"]: h for h in snap["config"]["hosts"]}
        self.assertEqual(hosts["bay-claw"]["max_lanes"], 2)
        self.assertEqual(hosts["bay-claw"]["auto_lanes"], 2)
        self.assertEqual(hosts["bay-claw"]["work_lanes"], 1)
        self.assertEqual(hosts["archlinux"]["max_lanes"], 4)
        self.assertEqual(hosts["archlinux"]["auto_lanes"], 3)
        self.assertEqual(hosts["archlinux"]["work_lanes"], 2)
        self.assertEqual(hosts["asus-nix"]["online"], False)
        self.assertEqual(hosts["asus-nix"]["auto_lanes"], 1)
        self.assertEqual(snap["config"]["kube_watch"]["mode"], "propose_and_renovate")
        self.assertEqual(
            snap["config"]["releases"],
            {
                "auto_deploy_dev": True,
                "auto_deploy_prod": False,
                "bypass_risk_gates": False,
                "auto_remediate_failures": False,
                "approval_reminder_seconds": 1800.0,
                "auto_open_deployments": True,
            },
        )
        self.assertTrue(snap["config"]["gates"]["intake"])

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

    def test_live_agents_enriched_and_summarized_in_snapshot_and_kpis(self) -> None:
        raw_agents = [
            {"address": "p-b", "local_address": "p-b", "machine": "local", "pane_id": "p-b", "name": "build-demo-1", "role": "build-demo-1", "kind": "agy", "status": "working", "status_kind": "", "origin": "factory", "space": "demo-1", "cwd": "/w/demo-1", "parent": ""},
            {"address": "bay-claw/t9", "local_address": "t9", "machine": "bay-claw", "pane_id": "t9", "name": "claude", "role": "", "kind": "claude", "status": "idle", "status_kind": "", "origin": "personal", "space": "docs", "cwd": "/home/linroot", "parent": ""},
        ]
        snap = self._build(live_agents=raw_agents)
        self.assertEqual(snap["schema"], 1)
        self.assertEqual(len(snap["agents"]), 2)
        self.assertEqual(snap["agents"][0]["lane_id"], "demo-1")
        self.assertEqual(snap["agent_summary"]["online"], 2)
        self.assertEqual(snap["agent_summary"]["working"], 1)
        self.assertEqual(snap["agent_summary"]["hosts_online"], 2)
        self.assertEqual(snap["kpis"]["agents_working"], 1)
        self.assertEqual(snap["kpis"]["agents_online"], 2)
        self.assertEqual(snap["kpis"]["agents_hosts_online"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "s.db")
            collected = collect_hq_snapshot(
                beads_fn=lambda: {"issues": [], "status_counts": {}},
                ledger=ledger,
                live_agents_fn=lambda: raw_agents,
            )
            self.assertEqual(collected["agent_summary"]["online"], 2)
            self.assertEqual(collected["kpis"]["agents_working"], 1)
            errored = collect_hq_snapshot(
                beads_fn=lambda: {"issues": [], "status_counts": {}},
                ledger=ledger,
                live_agents_fn=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            )
            self.assertIn("live_agents", errored["errors"])
            self.assertEqual(errored["agents"], [])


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


def _load_factory_ctl_module() -> Any:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_hq_snapshot_under_test", str(FACTORY_CTL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class LaneDecisionStateTests(unittest.TestCase):
    def _dec(self, eid: int, lane_id: str, did: str, at: float, **extra: Any) -> EventRecord:
        payload = {"decision_id": did, "lane_id": lane_id, "target_agent": "ceo", "option": "1", "decision": "Option 1: go"}
        payload.update(extra)
        return EventRecord(id=eid, lane_id=lane_id, kind="human_decision", payload=payload, created_at=at)

    def _delivered(self, eid: int, did: str, at: float, via: str = "ceo_inbox") -> EventRecord:
        return EventRecord(id=eid, lane_id=None, kind="human_decision_delivered", payload={"decision_id": did, "via": via}, created_at=at)

    def test_queued_sent_in_work_and_remote_states(self) -> None:
        from lib.hq_snapshot import build_lane_decision_states

        queued = _lane("q-1", status="NEEDS_USER", updated_at=NOW - 600)
        sent = _lane("s-1", status="NEEDS_CEO", updated_at=NOW - 600)
        working = _lane("w-1", status="RUN", updated_at=NOW - 30)
        reblocked = _lane("r-1", status="NEEDS_USER", updated_at=NOW - 10)
        done = _lane("d-1", status="DONE", updated_at=NOW - 10)
        from dataclasses import replace as dc_replace

        remote = dc_replace(_lane("archlinux:x-1", status="RUN", updated_at=NOW - 30), machine="archlinux")
        events = [
            self._dec(1, "q-1", "dec-q", NOW - 120),
            self._dec(2, "s-1", "dec-s", NOW - 120),
            self._delivered(3, "dec-s", NOW - 110),
            self._dec(4, "w-1", "dec-w", NOW - 300),
            self._delivered(5, "dec-w", NOW - 290, via="direct"),
            self._dec(6, "r-1", "dec-r", NOW - 300),
            self._delivered(7, "dec-r", NOW - 290),
            self._dec(8, "d-1", "dec-d", NOW - 300),
            self._dec(9, "x-1", "dec-x", NOW - 300, machine="archlinux"),
            self._delivered(10, "dec-x", NOW - 290),
            self._dec(11, "old-1", "dec-old", NOW - 7 * 3600),
        ]
        states = build_lane_decision_states(events, [queued, sent, working, reblocked, done, remote], now=NOW)
        self.assertEqual(states["q-1"]["state"], "queued")
        self.assertEqual(states["q-1"]["label"], "◌ DEC queued→CEO")
        self.assertEqual(states["s-1"]["state"], "with_agent")
        self.assertEqual(states["s-1"]["via"], "ceo_inbox")
        self.assertEqual(states["w-1"]["state"], "in_work")
        self.assertEqual(states["archlinux:x-1"]["state"], "in_work")
        self.assertNotIn("r-1", states)
        self.assertNotIn("d-1", states)
        self.assertNotIn("old-1", states)

    def test_snapshot_exposes_lane_decision_and_uses_decision_events(self) -> None:
        lane = _lane("demo-1", status="NEEDS_CEO", updated_at=NOW - 600)
        snap = build_hq_snapshot(
            beads_snapshot={},
            lanes=[lane],
            releases=[],
            events=[],
            alerts=[],
            stats_report=None,
            now=NOW,
            decision_events=[self._dec(1, "demo-1", "dec-1", NOW - 60), self._delivered(2, "dec-1", NOW - 50)],
        )
        row = next(r for r in snap["lanes"] if r["lane_id"] == "demo-1")
        self.assertEqual(row["decision"]["state"], "with_agent")
        self.assertEqual(snap["lane_decisions"]["demo-1"]["decision_id"], "dec-1")
        self.assertEqual(snap["recent_decisions"][0]["decision_id"], "dec-1")
        self.assertTrue(snap["recent_decisions"][0]["delivered"])


class HqSnapshotSyncDecouplingTests(unittest.TestCase):
    def _run_snapshot(self, sync_tokens: bool | None) -> dict[str, Any]:
        cli = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp) / "brain"
            brain_dir.mkdir()
            cal_log = Path(tmp) / "calibration.jsonl"
            cal_log.write_text("", encoding="utf-8")
            db_path = Path(tmp) / "state.db"
            args = argparse.Namespace(
                db=str(db_path),
                since="all",
                no_stats=False,
                no_skills=False,
                no_agents=True,
                local=True,
                sync_tokens=sync_tokens,
                pretty=False,
                backend=None,
                repo=None,
                max_lanes=None,
            )
            fleet_cfg = mock.Mock()
            fleet_cfg.is_worker.return_value = False
            fleet_cfg.is_master.return_value = False
            fleet_cfg.master = None

            def fake_collect(**kwargs: Any) -> dict:
                if kwargs.get("stats_with_fleet_fn") is not None:
                    kwargs["stats_with_fleet_fn"](None, [], [])
                if kwargs.get("skills_with_fleet_fn") is not None:
                    kwargs["skills_with_fleet_fn"](None, [], [], [])
                return {"schema": 1}

            buf = io.StringIO()
            with (
                mock.patch.object(cli, "load_fleet_config", return_value=fleet_cfg),
                mock.patch.object(cli, "load_gate_modes", return_value={}),
                mock.patch.object(cli, "load_experiments_config", return_value=None),
                mock.patch.object(cli, "DEFAULT_AGY_BRAIN_DIR", brain_dir),
                mock.patch.object(cli, "DEFAULT_CALIBRATION_LOG", cal_log),
                mock.patch.object(cli, "collect_hq_snapshot", side_effect=fake_collect),
                mock.patch.object(cli, "compute_stats", return_value={}) as stats_spy,
                mock.patch.object(cli, "compute_skills_report", return_value={}) as skills_report_spy,
                mock.patch.object(cli, "sync_incremental_tokens") as tokens_spy,
                mock.patch.object(cli, "sync_incremental_skills") as skills_spy,
                contextlib.redirect_stdout(buf),
            ):
                rc = cli.cmd_hq_snapshot(args)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["schema"], 1)
            return {
                "stats_spy": stats_spy,
                "skills_report_spy": skills_report_spy,
                "tokens_spy": tokens_spy,
                "skills_spy": skills_spy,
            }

    def test_default_snapshot_is_read_only_even_with_brain_dir(self) -> None:
        spies = self._run_snapshot(None)
        spies["tokens_spy"].assert_not_called()
        spies["skills_spy"].assert_not_called()
        self.assertIs(spies["stats_spy"].call_args.kwargs["sync_tokens"], False)
        skills_ledger = spies["skills_report_spy"].call_args.args[0]
        self.assertTrue(skills_ledger.read_only)

    def test_no_sync_tokens_flag_stays_read_only(self) -> None:
        spies = self._run_snapshot(False)
        spies["tokens_spy"].assert_not_called()
        spies["skills_spy"].assert_not_called()
        self.assertIs(spies["stats_spy"].call_args.kwargs["sync_tokens"], False)

    def test_explicit_sync_tokens_opt_in_syncs(self) -> None:
        spies = self._run_snapshot(True)
        self.assertIs(spies["stats_spy"].call_args.kwargs["sync_tokens"], True)
        spies["skills_spy"].assert_called_once()


class WatchSyncOwnershipTests(unittest.TestCase):
    def _run_watch(self, *, lock_fd: int | None, dry_run: bool, tick_offsets: list[float]) -> dict[str, Any]:
        cli = _load_factory_ctl_module()
        clock = {"t": 1000.0}
        agents = [{"name": "ceo", "pane_id": "p-ceo"}]
        ctl = mock.Mock()
        ctl.dry_run = dry_run
        ctl._fleet_snapshots = []
        ctl.ledger.list_lanes.return_value = []
        ctl.ledger.list_events.return_value = []
        ctl.herdr.is_inside_herdr.return_value = True
        ctl.herdr.agent_list.return_value = agents
        hooks = {
            "fetch_bead_detail_fn": lambda *_a: (None, None),
            "agent_statuses_fn": lambda: {},
            "ceo_status_fn": lambda: (False, ""),
            "fleet_snapshots_fn": lambda: [],
            "remote_release_action_fn": lambda *_a: "",
            "remote_alert_action_fn": lambda *_a: "",
            "max_lanes": 4,
            "is_master": False,
        }

        def fake_tui(*_a: Any, **kwargs: Any) -> str:
            tick = kwargs["watch_tick_fn"]
            for offset in tick_offsets:
                clock["t"] = 1000.0 + offset
                tick()
            return "quit"

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            ctl.ledger.db_path = db_path
            args = argparse.Namespace(
                once=False,
                quiet=False,
                interval=0.05,
                sort="urgency",
                filter="all",
                backend=None,
                db=str(db_path),
                plain=False,
                limit=None,
                tab="lanes",
            )
            with (
                mock.patch.object(cli, "_make_controller", return_value=ctl),
                mock.patch.object(cli, "_make_hq_tui_hooks", return_value=hooks),
                mock.patch.object(cli, "_herdr_agent_snapshot", return_value=({}, False, "")),
                mock.patch.object(cli, "acquire_watch_lock", return_value=lock_fd),
                mock.patch.object(cli, "release_watch_lock"),
                mock.patch.object(cli, "_source_fingerprint", return_value="fp"),
                mock.patch.object(cli, "emit_self_resume"),
                mock.patch.object(cli, "clear_self_resume"),
                mock.patch.object(cli, "run_hq_tui", side_effect=fake_tui),
                mock.patch.object(cli, "sync_incremental_tokens") as tokens_spy,
                mock.patch.object(cli, "sync_incremental_skills") as skills_spy,
                mock.patch.object(cli.sys.stdout, "isatty", return_value=True),
                mock.patch.object(cli.sys.stdin, "isatty", return_value=True),
                mock.patch.object(cli.time, "time", side_effect=lambda: clock["t"]),
            ):
                rc = cli.cmd_watch(args)
        self.assertEqual(rc, 0)
        return {"ctl": ctl, "tokens_spy": tokens_spy, "skills_spy": skills_spy, "agents": agents}

    def test_watch_lock_holder_syncs_at_most_once_per_interval(self) -> None:
        res = self._run_watch(lock_fd=7, dry_run=False, tick_offsets=[0.0, 30.0, 70.0])
        self.assertEqual(res["ctl"].process_all.call_count, 3)
        self.assertEqual(res["tokens_spy"].call_count, 2)
        self.assertEqual(res["skills_spy"].call_count, 2)
        self.assertEqual(res["tokens_spy"].call_args.kwargs["herdr_agents"], res["agents"])
        self.assertEqual(res["skills_spy"].call_args.kwargs["herdr_agents"], res["agents"])

    def test_watch_without_lock_never_syncs(self) -> None:
        res = self._run_watch(lock_fd=None, dry_run=False, tick_offsets=[0.0, 70.0, 200.0])
        res["ctl"].process_all.assert_not_called()
        res["tokens_spy"].assert_not_called()
        res["skills_spy"].assert_not_called()

    def test_dry_run_watch_never_syncs(self) -> None:
        res = self._run_watch(lock_fd=7, dry_run=True, tick_offsets=[0.0, 70.0])
        self.assertEqual(res["ctl"].process_all.call_count, 2)
        res["tokens_spy"].assert_not_called()
        res["skills_spy"].assert_not_called()


class HqTuiReadOnlyTests(unittest.TestCase):
    def test_run_hq_tui_render_path_never_syncs(self) -> None:
        from lib import hq_tui

        self.assertFalse(hasattr(hq_tui, "sync_incremental_skills"))

        class FakeScreen:
            def __init__(self) -> None:
                self._polls = 0

            def keypad(self, _flag: bool) -> None:
                pass

            def timeout(self, _ms: int) -> None:
                pass

            def getmaxyx(self) -> tuple[int, int]:
                return (24, 120)

            def erase(self) -> None:
                pass

            def clear(self) -> None:
                pass

            def addnstr(self, _row: int, _col: int, _text: str, _n: int, _attr: int = 0) -> None:
                pass

            def refresh(self) -> None:
                pass

            def getch(self) -> int:
                self._polls += 1
                if self._polls >= 10:
                    return ord("q")
                time.sleep(0.05)
                return -1

        def _fake_wrapper(fn: Any) -> None:
            fn(FakeScreen())

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            with (
                mock.patch.object(hq_tui.curses, "wrapper", side_effect=_fake_wrapper),
                mock.patch.object(hq_tui.curses, "curs_set", side_effect=hq_tui.curses.error()),
                mock.patch.object(hq_tui, "_init_color_attrs", return_value={}),
                mock.patch.object(hq_tui, "compute_stats", return_value={}) as stats_spy,
                mock.patch.object(hq_tui, "compute_skills_report", return_value={}),
            ):
                outcome = hq_tui.run_hq_tui(
                    None,
                    ledger_factory=lambda: ledger,
                    initial_tab="dash",
                    sync_tokens="incremental",
                    interval=0.05,
                )
            self.assertEqual(outcome, "quit")
            self.assertGreaterEqual(stats_spy.call_count, 1)
            for call in stats_spy.call_args_list:
                self.assertIs(call.kwargs["sync_tokens"], False)
            self.assertEqual(ledger.list_lanes(active_only=False), [])

    def test_release_decision_surfaces_hold_and_auto_deploy_pause_reason(self) -> None:
        from lib.hq_snapshot import build_pending_decisions
        from lib.releases import ReleasesConfig

        held_rel = ReleaseRecord(
            release_id="archlinux:government-tenders-7945142d",
            lane_id="gt-1",
            issue_id="gt-1",
            repo_root="/tmp/gt",
            repo_name="government-tenders",
            repo_slug="me/government-tenders",
            base_branch="main",
            commit_sha="7945142d9d7f",
            pr_number=None,
            pr_url=None,
            tag="7945142",
            status="await_deploy_approval",
            ci_state="success",
            ci_checks={},
            failed_checks=[],
            risk_flags=[],
            stages=[{"name": "government-tenders-bay", "cluster": "bay", "env": "prod", "hold": True}],
            current_stage_idx=0,
            deploy_mode="manual",
            deploy_pid=None,
            deploy_log_path=None,
            kube_pr_number=None,
            kube_pr_url=None,
            kube_merge_sha=None,
            previous_pins={},
            rollback_cmd=None,
            rollout_detail=None,
            last_notified_key=None,
            error_summary=None,
            created_at=NOW - 200,
            updated_at=NOW - 50,
            completed_at=None,
            machine="archlinux",
        )

        decs_hold = build_pending_decisions(
            alerts=[],
            lanes=[],
            releases=[held_rel],
            releases_cfg=ReleasesConfig(auto_deploy_dev=True, auto_deploy_prod=True, bypass_risk_gates=False),
        )
        self.assertEqual(len(decs_hold), 1)
        self.assertTrue(decs_hold[0]["stage_hold"])
        self.assertEqual(decs_hold[0]["auto_deploy_reason"], "stage_on_hold")
        self.assertIn("Hold: true (stage held in kube-lvl47 auto-deploy.yaml)", decs_hold[0]["body"])
        self.assertIn("Auto-deploy paused: stage_on_hold", decs_hold[0]["body"])

        decs_bypass = build_pending_decisions(
            alerts=[],
            lanes=[],
            releases=[held_rel],
            releases_cfg=ReleasesConfig(auto_deploy_dev=True, auto_deploy_prod=True, bypass_risk_gates=True),
        )
        self.assertEqual(decs_bypass[0]["auto_deploy_reason"], "auto_deploy_prod")
        self.assertIn("Auto-deploy: eligible (auto_deploy_prod; pending next watcher tick)", decs_bypass[0]["body"])

        risky_rel = ReleaseRecord(
            **{
                **held_rel.to_dict(),
                "release_id": "demo-risky",
                "repo_name": "demo",
                "risk_flags": ["db-migration"],
                "stages": [{"name": "prod-bay", "cluster": "bay", "env": "prod", "hold": False}],
            }
        )
        snap = build_hq_snapshot(
            beads_snapshot={"issues": [], "status_counts": {}, "errors": {}},
            lanes=[],
            releases=[risky_rel],
            events=[],
            alerts=[],
            stats_report=None,
            config_summary={
                "releases": {
                    "auto_deploy_dev": True,
                    "auto_deploy_prod": True,
                    "bypass_risk_gates": False,
                }
            },
            now=NOW,
        )
        self.assertEqual(len(snap["decisions"]), 1)
        self.assertFalse(snap["decisions"][0]["stage_hold"])
        self.assertEqual(snap["decisions"][0]["auto_deploy_reason"], "high_risk_flags:db-migration")
        self.assertIn("Auto-deploy paused: high_risk_flags:db-migration", snap["decisions"][0]["body"])
        self.assertNotIn("Hold: true", snap["decisions"][0]["body"])

    def test_collect_hq_snapshot_merges_remote_agent_tasks_and_initial_model_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "fed-master.db")
            local_lane = ledger.create_lane(
                lane_id="local-1",
                issue_id="local-1",
                repo_root="/tmp/demo",
                repo_name="demo",
                worktree_path="/tmp/wt/local-1",
                branch="factory/local-1",
                base_branch="main",
                base_sha="abc",
                delivery_mode="deliver",
                delivery_style="direct_squash",
                lane_count=2,
                builder_model="gemini-helium-xhigh",
                pipeline_meta={"initial_builder_model": "gemini-helium-high"},
            )
            ledger.update_lane(
                local_lane.lane_id,
                stage="done",
                status="DONE",
                first_pass_accept=0,
                repair_rounds=1,
                completed_at=local_lane.created_at + 120.0,
            )
            t_local = ledger.start_agent_task(
                lane_id="local-1",
                role="build",
                stage="implement",
                action="implement",
                model="gemini-helium-high",
                started_at=NOW - 200.0,
            )
            ledger.finish_agent_task(t_local.id, status="completed", outcome="ok", ended_at=NOW - 140.0)

            remote_lane = LaneRecord(
                **{
                    **_lane("archlinux:rem-1", stage="done", status="DONE", updated_at=NOW - 30).to_dict(),
                    "builder_model": "gemini-helium-high",
                    "first_pass_accept": 1,
                    "repair_rounds": 0,
                    "completed_at": NOW - 3500,
                    "pipeline_meta": {},
                    "machine": "archlinux",
                }
            )
            remote_snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                host_name="archlinux",
                ts=NOW,
                lanes=[remote_lane],
                agent_tasks=[
                    AgentTaskRecord(
                        id=10,
                        lane_id="archlinux:rem-1",
                        role="build",
                        stage="implement",
                        action="implement",
                        attempt=1,
                        model="gemini-helium-high",
                        pane_id="archlinux:p3",
                        status="completed",
                        outcome="ok",
                        started_at=NOW - 100.0,
                        ended_at=NOW - 60.0,
                        meta={},
                        machine="archlinux",
                    ),
                    AgentTaskRecord(
                        id=11,
                        lane_id="archlinux:rem-1",
                        role="brain",
                        stage="review",
                        action="review",
                        attempt=1,
                        model="gemini-4-neon-high",
                        pane_id="archlinux:p2",
                        status="completed",
                        outcome="PASS",
                        started_at=NOW - 50.0,
                        ended_at=NOW - 20.0,
                        meta={},
                        machine="archlinux",
                    ),
                ],
            )
            legacy_remote = RemoteHostSnapshot(
                machine="legacy-node",
                state="connected",
                ok=True,
                role="worker",
                host_name="legacy-node",
                ts=NOW,
            )
            snap = collect_hq_snapshot(
                beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "repo_paths": [], "status_counts": {}, "errors": {}, "issues": []},
                ledger=ledger,
                stats_with_fleet_fn=lambda since_ts, ex_lanes, ex_tok: compute_stats(
                    ledger,
                    since=since_ts,
                    include_jev=False,
                    extra_lanes=ex_lanes,
                    extra_token_usage=ex_tok,
                ),
                fleet_snapshots_fn=lambda: [remote_snap, legacy_remote],
            )
        json.dumps(snap)
        by_model = {r["key"]: r for r in snap["stats"]["model_breakdown"]}
        self.assertIn("gemini-helium-high", by_model)
        self.assertNotIn("gemini-helium-xhigh", by_model)
        row = by_model["gemini-helium-high"]
        self.assertEqual(row["total_lanes"], 2)
        self.assertEqual(row["completed_lanes"], 2)
        self.assertEqual(row["first_pass_rate"], 0.5)
        self.assertEqual(row["avg_repair_rounds"], 0.5)
        self.assertEqual(row["upgraded_lanes"], 1)
        self.assertEqual(row["upgraded_to"], {"gemini-helium-xhigh": 1})

        at = snap["stats"]["agent_tasks"]
        self.assertEqual(at["total"], 3)
        self.assertEqual(at["by_status"]["completed"], 3)
        self.assertEqual(at["by_role_model"]["build:gemini-helium-high"]["total"], 2)
        self.assertEqual(at["by_role_model"]["build:gemini-helium-high"]["median_duration_seconds"], 50.0)
        self.assertEqual(at["by_role_model"]["brain:gemini-4-neon-high"]["total"], 1)
        self.assertEqual(at["by_role_model"]["brain:gemini-4-neon-high"]["median_duration_seconds"], 30.0)

    def test_niche_research_config_sanitization_and_snapshot_collection(self) -> None:
        from lib.niche_researcher import (
            NicheResearcherConfig,
            save_niche_researcher_config,
            summarize_niche_researcher_state,
        )

        cfg_out = build_config_snapshot(
            proactive_cfg=ProactiveConfig(),
            fleet_cfg=FleetConfig(),
            niche_research_cfg={
                "enabled": True,
                "paused": False,
                "base_url": "https://niches.butakov.su",
                "api_token": "secret-should-be-stripped",
                "token_configured": True,
            },
        )
        self.assertIn("niche_research", cfg_out)
        self.assertNotIn("api_token", cfg_out["niche_research"])
        self.assertTrue(cfg_out["niche_research"]["token_configured"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            nr_cfg_path = root / "niche-researcher.json"
            nr_state_path = root / "niche-state.json"
            save_niche_researcher_config(
                NicheResearcherConfig(
                    enabled=True,
                    paused=False,
                    default_region="ES",
                    state_file=str(nr_state_path),
                    wake_file=str(root / "wake.json"),
                ),
                config_path=nr_cfg_path,
            )
            nr_state_path.write_text(
                json.dumps(
                    {
                        "last_run_at": "2026-12-29T03:05:00Z",
                        "last_job_id": "nr-42",
                        "last_ok": True,
                        "last_crawl": {
                            "job_id": "nr-42",
                            "region_code": "ES",
                            "signals_crawled": 12,
                            "sources_ok": ["reddit_es", "meneame_es"],
                            "sources_ok_count": 2,
                            "crawl_errors": [],
                            "crawl_errors_count": 0,
                            "source_health": "healthy",
                            "duration_ms": 840,
                        },
                        "recent_jobs": [
                            {
                                "job_id": "nr-42",
                                "region_code": "ES",
                                "ok": True,
                                "opportunities_created": 3,
                                "sources_ok_count": 2,
                                "crawl_errors_count": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            ledger.record_niche_promotion(
                idempotency_key="promo-es-1",
                cluster_id=12,
                repo="niche-finder",
                repo_path="/home/linroot/code/niche-finder",
                issue_id="nf-202",
                title="VeriFactu SMB helper",
                requested_by="linroot",
                note="",
                payload={},
                now=NOW - 60,
            )
            ro_ledger = FactoryLedger(db_path=root / "state.db", read_only=True)
            snap = collect_hq_snapshot(
                beads_fn=lambda: {
                    "repos_scanned": 0,
                    "repos_with_beads": 0,
                    "repo_paths": [],
                    "status_counts": {},
                    "errors": {},
                    "issues": [],
                },
                ledger=ro_ledger,
                niche_research_fn=lambda: summarize_niche_researcher_state(
                    ro_ledger,
                    config_path=nr_cfg_path,
                    env={"NICHE_FINDER_API_TOKEN": "top-secret-value"},
                    now=NOW,
                ),
            )
        encoded = json.dumps(snap)
        self.assertNotIn("top-secret-value", encoded)
        nr = snap["niche_research"]
        self.assertIsInstance(nr, dict)
        self.assertTrue(nr["enabled"])
        self.assertTrue(nr["token_configured"])
        self.assertEqual(nr["last_crawl"]["source_health"], "healthy")
        self.assertEqual(nr["last_crawl"]["signals_crawled"], 12)
        self.assertEqual(nr["promotions"]["total"], 1)
        self.assertEqual(nr["promotions"]["recent"][0]["issue_id"], "nf-202")


if __name__ == "__main__":
    unittest.main()
