"""Tests for Factory HQ Phase 1 (rotation safety, wake fault-tolerance, replay race) & Phase 2 (auto-approve DONE, HELD state, CEO inbox, slim fleet polling)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_LIB_PARENT = WORKTREE_ROOT / "factory" / ".config" / "factory"
PROMPTS_DIR = FACTORY_LIB_PARENT / "prompts"
if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib.artifacts import factory_dir, write_json  # noqa: E402
from lib.controller import FactoryController, _excerpt_hash, _normalize_excerpt_for_hash  # noqa: E402
from lib.dashboard import describe_lane_status  # noqa: E402
from lib.fleet import (  # noqa: E402
    FleetConfig,
    FleetMachine,
    build_local_snapshot,
    collect_fleet_snapshots,
    deserialize_remote_snapshot,
)
from lib.herdr_client import HerdrClient, HerdrError  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.proactive import ProactiveConfig, evaluate_proactive_tick  # noqa: E402


def _load_cli_module():
    cli_path = WORKTREE_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
    loader = importlib.machinery.SourceFileLoader("factory_ctl_hq_rel", str(cli_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


class TestFactoryHqReliabilityAndLatency(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="factory-hq-rel-")
        self.tmp_path = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write_transcript(self, brain_dir: Path, sid: str, records: list[dict[str, Any]]) -> Path:
        tp = brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return tp

    def test_rotation_uses_session_turns_and_age_not_pane_lifetime_counters(self) -> None:
        hq_dir = self.tmp_path / "hq"
        hq_dir.mkdir(parents=True, exist_ok=True)
        brain_dir = self.tmp_path / "brain"
        ledger = FactoryLedger(db_path=hq_dir / "state.db")
        sid = "11111111-1111-4111-8111-111111111111"
        recent_start = datetime.fromtimestamp(time.time() - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_done = datetime.fromtimestamp(time.time() - 180, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write_transcript(
            brain_dir,
            sid,
            [
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": recent_start, "content": "hi"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": recent_done,
                    "input_tokens": 5000,
                    "cache_read_tokens": 92000,
                    "content": "Standing by idle.",
                },
            ],
        )
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            dry_run=False,
            prompts_dir=PROMPTS_DIR,
            agy_brain_dir=brain_dir,
        )
        now_ms = int(time.time() * 1000)
        workspaces = [{"workspace_id": "ws-hq", "name": "factory-hq"}]
        agents = [
            {
                "name": "ceo",
                "workspace_id": "ws-hq",
                "pane_id": "t37",
                "agent_status": "done",
                "turn": 284,  # Pane-lifetime counter >= 120 must NOT trigger rotation!
                "created_ms": now_ms - 258_000_000,  # 3-day-old pane must NOT trigger age rotation!
                "agent_session": {"kind": "id", "value": sid},
            }
        ]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res["rotated_count"], 0)
        role_res = res["roles"][0]
        self.assertEqual(role_res["reason"], "not_due")
        self.assertEqual(role_res["turns"], 1)
        self.assertLess(role_res["age_seconds"], 3600.0)
        stop_mock.assert_not_called()

    def test_rotation_refuses_to_kill_active_mid_turn_or_recently_prompted_hq(self) -> None:
        hq_dir = self.tmp_path / "hq-guard"
        hq_dir.mkdir(parents=True, exist_ok=True)
        brain_dir = self.tmp_path / "brain-guard"
        ledger = FactoryLedger(db_path=hq_dir / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            dry_run=False,
            prompts_dir=PROMPTS_DIR,
            agy_brain_dir=brain_dir,
        )
        old_ts = "2026-12-10T00:00:00Z"
        now_iso = datetime.fromtimestamp(time.time() - 5, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        workspaces = [{"workspace_id": "ws-hq", "name": "factory-hq"}]

        # Case 1: Last transcript record is GENERIC (tool just finished, CEO still deciding next step).
        sid_generic = "22222222-2222-4222-8222-222222222222"
        self._write_transcript(
            brain_dir,
            sid_generic,
            [
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": old_ts},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": old_ts, "input_tokens": 5000, "cache_read_tokens": 260000, "content": ""},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "created_at": old_ts, "content": "Command exited with code 0"},
            ],
        )
        agents_generic = [{"name": "ceo", "workspace_id": "ws-hq", "pane_id": "t37", "agent_status": "done", "agent_session": {"value": sid_generic}}]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_generic),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res1 = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res1["rotated_count"], 0)
        self.assertEqual(res1["roles"][0]["reason"], "transcript_mid_turn:generic")
        stop_mock.assert_not_called()

        # Case 2: Last transcript record is USER_INPUT (PROACTIVE_DIGEST / FACTORY_EVENT just arrived).
        sid_user = "33333333-3333-4333-8333-333333333333"
        self._write_transcript(
            brain_dir,
            sid_user,
            [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": old_ts, "input_tokens": 5000, "cache_read_tokens": 260000, "content": "Done"},
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": now_iso, "content": "FACTORY_EVENT {}"},
            ],
        )
        agents_user = [{"name": "ceo", "workspace_id": "ws-hq", "pane_id": "t37", "agent_status": "done", "agent_session": {"value": sid_user}}]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_user),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res2 = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res2["rotated_count"], 0)
        self.assertEqual(res2["roles"][0]["reason"], "transcript_mid_turn:user_input")
        stop_mock.assert_not_called()

        # Case 3: Recent transcript activity (< 60s) blocks rotation even after final PLANNER_RESPONSE.
        sid_recent = "44444444-4444-4444-8444-444444444444"
        self._write_transcript(
            brain_dir,
            sid_recent,
            [
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": old_ts},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": now_iso, "input_tokens": 5000, "cache_read_tokens": 260000, "content": "Standing by."},
            ],
        )
        agents_recent = [{"name": "ceo", "workspace_id": "ws-hq", "pane_id": "t37", "agent_status": "done", "agent_session": {"value": sid_recent}}]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_recent),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res3 = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res3["rotated_count"], 0)
        self.assertIn("transcript_recent", res3["roles"][0]["reason"])
        stop_mock.assert_not_called()

        # Case 4: Prompt dispatched in this controller within quiet window blocks rotation.
        sid_idle = "55555555-5555-4555-8555-555555555555"
        self._write_transcript(
            brain_dir,
            sid_idle,
            [
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": old_ts},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": old_ts, "input_tokens": 5000, "cache_read_tokens": 260000, "content": "Idle."},
            ],
        )
        ctl._record_singleton_prompt("ceo")
        agents_idle = [{"name": "ceo", "workspace_id": "ws-hq", "pane_id": "t37", "agent_status": "done", "agent_session": {"value": sid_idle}}]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_idle),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res4 = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res4["rotated_count"], 0)
        self.assertEqual(res4["roles"][0]["reason"], "recent_prompt")
        stop_mock.assert_not_called()

        # Case 5: Second live agent_list recheck catches race where CEO flipped to working before stop.
        ctl._singleton_last_prompt_at.clear()
        agents_working = [{"name": "ceo", "workspace_id": "ws-hq", "pane_id": "t37", "agent_status": "working", "agent_session": {"value": sid_idle}}]
        with (
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", side_effect=[agents_idle, agents_working]),
            mock.patch.object(herdr, "stop_pane_agent") as stop_mock,
        ):
            res5 = ctl.rotate_hq(role="ceo", if_due=True, reason="auto_threshold")
        self.assertEqual(res5["rotated_count"], 0)
        self.assertEqual(res5["roles"][0]["reason"], "agent_working")
        stop_mock.assert_not_called()

    def test_wake_ceo_survives_blocked_ceo_queues_inbox_and_flushes_by_priority(self) -> None:
        repo = self.tmp_path / "demo"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=False)

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane1 = ctl.spawn(repo, "blk-1", title="Blocked lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane2 = ctl.spawn(repo, "dn-2", title="Done lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane3 = ctl.spawn(repo, "st-3", title="Stale lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane4 = ctl.spawn(repo, "run-4", title="Self-healed lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)

        lane1 = ledger.update_lane(lane1.lane_id, status="NEEDS_CEO")
        lane2 = ledger.update_lane(lane2.lane_id, stage="done", status="DONE")
        lane3 = ledger.update_lane(lane3.lane_id, status="NEEDS_CEO")
        lane4 = ledger.update_lane(lane4.lane_id, status="NEEDS_CEO")

        # Simulate CEO blocked on permission dialog: _wake_ceo must NOT raise HerdrError!
        blocked_err = HerdrError("t37 is blocked (permission)", returncode=9, stderr='{"error":{"kind":"blocked"}}')
        with (
            mock.patch.object(herdr, "agent_prompt", side_effect=blocked_err),
            mock.patch.object(herdr, "agent_read", return_value="3. Yes, allow"),
            mock.patch.object(herdr, "notification_show"),
        ):
            woke1 = ctl._wake_ceo(lane2, "done:2", {"event": "DONE", "lane_id": lane2.lane_id})
            woke2 = ctl._wake_ceo(lane3, "stale:3", {"event": "STALE", "lane_id": lane3.lane_id})
            woke3 = ctl._wake_ceo(lane1, "block:1", {"event": "BLOCKED", "lane_id": lane1.lane_id})
            woke4 = ctl._wake_ceo(lane4, "block:4", {"event": "BLOCKED", "lane_id": lane4.lane_id})

        self.assertTrue(woke1 and woke2 and woke3 and woke4)
        # last_ceo_wake_key persisted so Gate 3 won't loop!
        self.assertEqual(ledger.get_lane(lane1.lane_id).last_ceo_wake_key, "block:1")
        self.assertEqual(len(ctl._ceo_inbox), 4)
        # lane4 self-heals back to RUN before flush -> pruned automatically!
        ledger.update_lane(lane4.lane_id, status="RUN")
        # ceo_blocked alert opened cleanly.
        open_ceo_alerts = ledger.list_alerts(open_only=True)
        self.assertTrue(any(a.source == "ceo_blocked" for a in open_ceo_alerts))

        # While CEO is working/blocked, flush does nothing.
        sent_prompts: list[str] = []
        with mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent_prompts.append(msg)):
            self.assertEqual(ctl._flush_ceo_inbox("working"), 0)
            self.assertEqual(ctl._flush_ceo_inbox("blocked"), 0)
            flushed = ctl._flush_ceo_inbox("done")

        self.assertEqual(flushed, 3)
        self.assertEqual(len(sent_prompts), 1)
        lines = sent_prompts[0].splitlines()
        # Priority order: BLOCKED first, STALE second, DONE third.
        self.assertIn('"event": "BLOCKED"', lines[0])
        self.assertIn('"event": "STALE"', lines[1])
        self.assertIn('"event": "DONE"', lines[2])

    def test_remote_packet_relayed_before_ceo_session_epoch_is_not_dropped(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "master.db")
        herdr = HerdrClient(dry_run=False)
        master_cfg = FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",))
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            fleet_config=master_cfg,
        )
        # Record a fresh CEO session epoch AFTER worker relayed packet.
        relayed_at = time.time() - 5.0
        ctl._record_ceo_session_epoch(reason="launch_cold")

        snap_raced = deserialize_remote_snapshot(
            "archlinux",
            {
                "host": "archlinux",
                "role": "worker",
                "lanes": [],
                "releases": [],
                "open_alerts": [],
                "recent_events": [],
                "pending_ceo_packets": [
                    {
                        "event": "BLOCKED",
                        "lane_id": "news-writer-wptq",
                        "stage": "deliver",
                        "failure": "blocked",
                        "wake_key": "block:deliver:blocked",
                        "relayed_to_master": True,
                        "relayed_at": relayed_at,
                    }
                ],
            },
        )
        prompts: list[str] = []
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[snap_raced]),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: prompts.append(msg)),
        ):
            ctl._poll_fleet_master(force=True)
        self.assertEqual(len(prompts), 1)
        self.assertIn("news-writer-wptq", prompts[0])

    def test_clean_done_auto_approves_without_waking_ceo_while_anomalies_still_wake(self) -> None:
        repo = self.tmp_path / "demo-done"
        wt_dir = self.tmp_path / "wt-done"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "done.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        # Clean lane: remote_verified + closeout done + honcho ok -> auto-approved, 0 CEO wakes!
        lane_clean = ctl.spawn(repo, "dn-clean", title="Clean ship", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        fdir_clean = factory_dir(lane_clean.worktree_path)
        ledger.update_lane(lane_clean.lane_id, stage="closeout", status="RUN", last_candidate_sha="sha-clean")
        write_json(fdir_clean / "delivery.json", {"status": "delivered", "remote_verified": True, "commit_sha": "abc123"})
        write_json(fdir_clean / "closeout.json", {"status": "done", "honcho": "Persisted conclusion id-1"})

        ctl.process_lane(ledger.get_lane(lane_clean.lane_id))
        updated = ledger.get_lane(lane_clean.lane_id)
        self.assertEqual(updated.stage, "done")
        self.assertEqual(updated.status, "DONE")
        self.assertEqual(updated.ceo_wakes, 0)
        self.assertTrue((fdir_clean / "hq_approved.json").is_file())
        approval_doc = json.loads((fdir_clean / "hq_approved.json").read_text(encoding="utf-8"))
        self.assertEqual(approval_doc["approved_by"], "auto_done")

        # Anomaly lane (honcho failed): must NOT auto-approve; must wake CEO!
        lane_anom = ctl.spawn(repo, "dn-anom", title="Honcho failed", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        fdir_anom = factory_dir(lane_anom.worktree_path)
        ledger.update_lane(lane_anom.lane_id, stage="closeout", status="RUN", last_candidate_sha="sha-anom")
        write_json(fdir_anom / "delivery.json", {"status": "delivered", "remote_verified": True})
        write_json(fdir_anom / "closeout.json", {"status": "done", "honcho": "failed: timeout"})

        ctl.process_lane(ledger.get_lane(lane_anom.lane_id))
        updated_anom = ledger.get_lane(lane_anom.lane_id)
        self.assertEqual(updated_anom.ceo_wakes, 1)
        self.assertFalse((fdir_anom / "hq_approved.json").is_file())

    def test_excerpt_hash_ignores_volatile_timers_spinners_and_token_bars(self) -> None:
        s1 = "⠋ Thinking | [▓░░░░░░░░░] 197k/1048k | Σ 111k | 5h [░░░░░] 13% ↻35m | 7d [▓▓░░░] 44% ↻3d20h | 1m18s"
        s2 = "⠸ Thinking | [▓▓░░░░░░░░] 206k/1048k | Σ 113k | 5h [░░░░░] 14% ↻15m | 7d [▓▓░░░] 45% ↻3d19h | 2m45s"
        self.assertEqual(_normalize_excerpt_for_hash(s1), _normalize_excerpt_for_hash(s2))
        self.assertEqual(_excerpt_hash(s1), _excerpt_hash(s2))

    def test_hold_lane_frees_capacity_skips_replay_and_auto_unholds_on_prereq_or_alert(self) -> None:
        repo = self.tmp_path / "demo-hold"
        wt_dir = self.tmp_path / "wt-hold"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "hold.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, max_lanes=2, dry_run=True)

        prereq = ctl.spawn(repo, "pr-1", title="Prereq fix", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        waiter = ctl.spawn(repo, "wt-1", title="Waiting PR", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(waiter.lane_id, stage="deliver", status="NEEDS_CEO", blocker_summary="semgrep")
        self.assertEqual(ledger.active_lane_count(), 2)

        held = ctl.hold_lane(waiter.lane_id, reason="Waiting on semgrep fix", wait_on_lane=prereq.lane_id)
        self.assertEqual(held.status, "HELD")
        # Slot freed for new work, dashboard shows Held, pending CEO packets skips HELD!
        self.assertEqual(ledger.active_lane_count(), 1)
        self.assertEqual(describe_lane_status(held).code, "held")
        self.assertEqual(ctl._collect_pending_ceo_packets(), [])

        # Proactive slot counting also excludes HELD while still deduplicating its issue_id.
        plan = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, max_auto_lanes=2),
            candidates=[],
            lanes=ledger.list_lanes(active_only=False),
            releases=[],
            recent_events=[],
        )
        self.assertEqual(plan.active_lanes, 1)

        # Completing prereq auto-unholds waiter and wakes CEO!
        ledger.update_lane(prereq.lane_id, stage="done", status="DONE", completed_at=time.time())
        ctl.process_all()
        unheld = ledger.get_lane(waiter.lane_id)
        self.assertEqual(unheld.status, "NEEDS_CEO")
        self.assertGreaterEqual(unheld.ceo_wakes, 1)

        # Alert-based auto-unhold.
        al, _ = ledger.open_alert("Operator decision", body="Choose option", source="ceo_notify")
        ctl.hold_lane(waiter.lane_id, reason="Waiting on operator", wait_on_alert=al.alert_id)
        self.assertEqual(ledger.get_lane(waiter.lane_id).status, "HELD")
        ledger.resolve_alerts(alert_id=al.alert_id, resolved_by="user")
        ctl.process_all()
        self.assertEqual(ledger.get_lane(waiter.lane_id).status, "NEEDS_CEO")

    def test_ceo_permissions_allow_global_flags_clear_blocker_and_hold(self) -> None:
        perms = json.loads((FACTORY_LIB_PARENT / "permissions.json").read_text(encoding="utf-8"))
        allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl --max-lanes)", allow)
        self.assertIn("command(factory-ctl clear-blocker)", allow)
        self.assertIn("command(factory-ctl hold)", allow)
        self.assertIn("command(factory-ctl unhold)", allow)

    def test_slim_fleet_snapshot_no_tokens_active_only_and_worker_fallback(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "snap.db")
        repo = self.tmp_path / "snap-repo"
        wt_dir = self.tmp_path / "snap-wt"
        _init_git_repo(repo)
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), prompts_dir=PROMPTS_DIR, dry_run=True)
        l1 = ctl.spawn(repo, "s-1", title="Active", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        l2 = ctl.spawn(repo, "s-2", title="Cleaned", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(l2.lane_id, status="CLEANED", completed_at=time.time())

        raw = build_local_snapshot(ledger, include_beads=False, include_skills=False, include_tokens=False, active_only_lanes=True)
        self.assertEqual([ln["lane_id"] for ln in raw["lanes"]], [l1.lane_id])
        self.assertEqual(raw["token_usage"], [])
        self.assertEqual(raw["skill_observations"], [])

        # Older remote worker rejecting --no-tokens falls back gracefully without failing snapshot.
        calls: list[list[str]] = []

        def fake_fetch(_m: str, argv: list[str], _t: float) -> dict[str, Any]:
            calls.append(list(argv))
            if "--no-tokens" in argv:
                raise RuntimeError("unrecognized arguments: --no-tokens")
            return raw

        cfg = FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",))
        snaps = collect_fleet_snapshots(
            cfg,
            include_beads=False,
            include_skills=False,
            include_tokens=False,
            machines_override=[FleetMachine(name="archlinux", state="connected")],
            fetch_fn=fake_fetch,
        )
        self.assertEqual(len(snaps), 1)
        self.assertTrue(snaps[0].ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("--no-tokens", calls[0])
        self.assertNotIn("--no-tokens", calls[1])

        # CLI parser accepts hold, unhold, and fleet snapshot --no-tokens/--active-only.
        cli = _load_cli_module()
        p = cli.build_parser()
        a_hold = p.parse_args(["hold", "lane-1", "--reason", "prereq", "--on-lane", "lane-0", "--hours", "4"])
        self.assertEqual(a_hold.on_lane, "lane-0")
        self.assertEqual(a_hold.hours, 4.0)
        a_snap = p.parse_args(["fleet", "snapshot", "--no-beads", "--no-skills", "--no-tokens", "--active-only"])
        self.assertTrue(a_snap.no_tokens)
        self.assertTrue(a_snap.active_only)


if __name__ == "__main__":
    unittest.main()
