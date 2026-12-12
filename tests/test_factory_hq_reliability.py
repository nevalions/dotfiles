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
from lib.controller import (  # noqa: E402
    FactoryController,
    _excerpt_hash,
    _normalize_excerpt_for_hash,
    extract_recommended_option,
    parse_decision_options,
)
from lib.dashboard import describe_lane_status  # noqa: E402
from lib.hq_tui import HqTuiState, handle_key, render_hq_tui_frame  # noqa: E402
from lib.stats import format_lane_sidebar_badge  # noqa: E402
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

    def test_operator_decision_parsing_durable_delivery_and_watch_replay(self) -> None:
        repo = self.tmp_path / "dec-repo"
        wt_dir = self.tmp_path / "dec-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "dec.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=False)

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl.spawn(repo, "kube-qwzly", title="Semgrep fix", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(lane.lane_id, stage="deliver", status="NEEDS_USER", blocker_summary="blocked")
        body = (
            "Decision: Choose how to unblock kube-lvl47.\n"
            "Options:\n"
            "1) (Recommended) Pivot to .semgrepignore + follow-up bead.\n"
            "2) Full Open WebUI CVE rebuild first.\n"
            "3) Cancel and hold.\n"
            "Recommended: Option 1"
        )
        al, _ = ledger.open_alert("kube-lvl47 deadlock", body=body, lane_id=lane.lane_id, source="ceo_notify")

        opts = parse_decision_options(body)
        self.assertEqual([k for k, _ in opts], ["1", "2", "3"])
        self.assertIn("Option 1", extract_recommended_option(body))

        pending = ctl.list_pending_decisions(include_remote=False)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["alert_id"], al.alert_id)
        self.assertEqual(len(pending[0]["options"]), 3)

        # When CEO is busy ("working"), decision persists durably and queues for factory-watch!
        busy_agents = [{"name": "ceo", "pane_id": "t37", "agent_status": "working"}]
        with (
            mock.patch.object(herdr, "agent_list", return_value=busy_agents),
            mock.patch.object(herdr, "agent_prompt") as prompt_mock,
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res = ctl.record_operator_decision(alert_id=al.alert_id, option="1", decision="go fast")
        self.assertEqual(res["delivery"], "queued_for_watch")
        self.assertTrue(res["alert_acked"])
        self.assertIn("Option 1:", res["decision"])
        self.assertIn("go fast", res["decision"])
        self.assertTrue((factory_dir(lane.worktree_path) / "operator_decision.json").is_file())
        prompt_mock.assert_not_called()

        # Watch picks up undelivered decision into top-priority inbox and delivers once CEO is idle!
        self.assertEqual(ctl._enqueue_pending_human_decisions(), 1)
        sent: list[str] = []
        with mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent.append(msg)):
            self.assertEqual(ctl._flush_ceo_inbox("working"), 0)
            flushed = ctl._flush_ceo_inbox("done")
        self.assertEqual(flushed, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn('"event": "HUMAN_DECISION"', sent[0])
        self.assertIn(res["decision_id"], sent[0])
        # Exact-once: second enqueue finds 0 undelivered decisions!
        self.assertEqual(ctl._enqueue_pending_human_decisions(), 0)

        # HELD sidebar badge check.
        held_lane = ctl.hold_lane(lane.lane_id, reason="waiting")
        tok, badge = format_lane_sidebar_badge(held_lane)
        self.assertEqual(tok, "factory_stats")
        self.assertTrue(badge.startswith("⏸HELD:"))

    def test_tui_decision_modal_select_option_note_and_submit(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "tui-dec.db")
        body = "Options:\n1) (Recommended) Pivot to .semgrepignore\n2) Full rebuild\n3) Cancel"
        al, _ = ledger.open_alert("Deadlock decision", body=body, lane_id="kube-lvl47-kube-qwzly", source="ceo_notify")

        state = HqTuiState(active_tab="dash", open_alerts=[al])
        # Press 'd' on Dash opens Decision modal with 3 parsed options.
        quit_flag, actions = handle_key(state, "d")
        self.assertFalse(quit_flag)
        self.assertTrue(state.decision_mode)
        self.assertEqual(state.decision_target_alert_id, al.alert_id)
        self.assertEqual(len(state.decision_options), 3)
        self.assertEqual(state.decision_selected_option, 0)

        # Press '2' selects Option 2, then type a note, render frame cleanly, and Enter submits.
        handle_key(state, "2")
        self.assertEqual(state.decision_selected_option, 1)
        for ch in "now":
            handle_key(state, ch)
        frame = render_hq_tui_frame(state, 100, 24)
        rendered_text = "\n".join(line.text for line in frame)
        self.assertIn("OPERATOR DECISION", rendered_text)
        self.assertIn("[Option 2] now_", rendered_text)

        quit_flag, actions = handle_key(state, "\n")
        self.assertFalse(quit_flag)
        self.assertFalse(state.decision_mode)
        self.assertIn("decision_action", actions)
        self.assertEqual(state.pending_decision_action, (al.alert_id, "kube-lvl47-kube-qwzly", "2", "now"))

        # CLI parser check for `factory-ctl decide`.
        cli = _load_cli_module()
        parsed = cli.build_parser().parse_args(["decide", al.alert_id, "--option", "1", "--note", "ship it", "--json"])
        self.assertEqual(parsed.target, al.alert_id)
        self.assertEqual(parsed.option, "1")
        self.assertEqual(parsed.note, "ship it")
        parsed_pos = cli.build_parser().parse_args(["decide", al.alert_id, "ship", "it", "--option", "1", "--json"])
        self.assertEqual(parsed_pos.target, al.alert_id)
        self.assertEqual(parsed_pos.decision, ["ship", "it"])
        self.assertEqual(parsed_pos.option, "1")
        self.assertTrue(parsed.json)

    def test_decisions_tab_watch_hydration_snapshot_and_up_decisions_workspace(self) -> None:
        from lib.hq_snapshot import build_hq_snapshot
        from lib.hq_tui import HqTuiState, handle_key, hydrate_state_from_hq_snapshot, render_hq_tui_frame

        ledger = FactoryLedger(db_path=self.tmp_path / "decisions-tab.db")
        ledger.create_lane(
            lane_id="kube-lvl47-kube-qwzly",
            issue_id="kube-qwzly",
            repo_root="/r/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path="/w/kube-qwzly",
            branch="factory/kube-qwzly",
            base_branch="main",
            base_sha="a" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.update_lane(
            "kube-lvl47-kube-qwzly",
            stage="deliver",
            status="NEEDS_USER",
            blocker_summary="Semgrep deadlock",
        )
        ledger.create_lane(
            lane_id="kube-lvl47-kube-d25f",
            issue_id="kube-d25f",
            repo_root="/r/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path="/w/kube-d25f",
            branch="factory/kube-d25f",
            base_branch="main",
            base_sha="b" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.update_lane(
            "kube-lvl47-kube-d25f",
            stage="deliver",
            status="HELD",
            blocker_summary="Held: waiting on kube-qwzly",
        )
        al, _created = ledger.open_alert(
            dedupe_key="lane:kube-lvl47-kube-qwzly:deadlock",
            title="Semgrep vs Trivy deadlock",
            body="Options:\n1) (Recommended) Pivot to .semgrepignore\n2) Full rebuild\nRecommended: Option 1",
            source="ceo_notify",
            lane_id="kube-lvl47-kube-qwzly",
        )
        ledger.record_event(
            "human_decision",
            {"decision_id": "dec-prev", "alert_id": "alert-prev", "option": "1", "decision": "Option 1: Ship", "title": "Prior"},
            lane_id="kube-lvl47-kube-qwzly",
        )
        ledger.record_event(
            "human_decision_delivered",
            {"decision_id": "dec-prev", "via": "direct"},
            lane_id="kube-lvl47-kube-qwzly",
        )

        snap = build_hq_snapshot(
            beads_snapshot={},
            lanes=ledger.list_lanes(active_only=False),
            releases=[],
            events=ledger.list_events(),
            alerts=ledger.list_alerts(open_only=True),
            stats_report=None,
            fleet_hosts=[{"machine": "archlinux", "ok": True, "active_lanes": 1, "open_alerts": 0, "blocked_lanes": 0}],
        )
        self.assertEqual(len(snap["decisions"]), 1)
        self.assertEqual(snap["decisions"][0]["recommended_key"], "1")
        self.assertEqual(len(snap["recent_decisions"]), 1)
        self.assertTrue(snap["recent_decisions"][0]["delivered"])

        # Remote worker hydration + Decisions tab rendering & key handling.
        state = HqTuiState(active_tab="dash")
        hydrate_state_from_hq_snapshot(state, snap, hq_machine="bay-claw")
        handle_key(state, "7")
        self.assertEqual(state.active_tab, "decisions")
        frame_txt = "\n".join(line.text for line in render_hq_tui_frame(state, 115, 32))
        self.assertIn("DECISIONS [HQ:bay-claw]", frame_txt)
        self.assertIn("PENDING HUMAN DECISIONS (1)", frame_txt)
        self.assertIn("Semgrep vs Trivy deadlock", frame_txt)
        self.assertIn("⏸Held 1", frame_txt)
        self.assertIn("✓ direct", frame_txt)

        # Pressing Enter opens decision modal with recommended Option 1 pre-selected.
        handle_key(state, "\n")
        self.assertTrue(state.decision_mode)
        self.assertEqual(state.decision_target_alert_id, al.alert_id)
        self.assertEqual(state.decision_selected_option, 0)

        # up_decisions creates dedicated factory-decisions space running `decide --watch`.
        class _FakeDecisionsHerdr(HerdrClient):
            def __init__(self) -> None:
                super().__init__(dry_run=True)
                self.pane_runs: list[tuple[str, str]] = []
                self.created: list[str] = []

            def is_inside_herdr(self) -> bool:
                return True

            def workspace_list(self) -> list[dict]:
                return [{"workspace_id": "ws-hq", "label": "factory-hq"}]

            def workspace_create(self, label: str, *, cwd: str | None = None, focus: bool = True) -> dict:
                self.created.append(label)
                return {"workspace_id": "ws-dec", "pane_id": "p-dec"}

            def workspace_move(self, workspace_id: str, *, insert_index: int) -> bool:
                return True

            def pane_run(self, pane_id: str, command: str) -> None:
                self.pane_runs.append((pane_id, command))

        herdr = _FakeDecisionsHerdr()
        ctl = FactoryController(ledger=ledger, herdr=herdr)
        up_res = ctl.up_decisions(hq_cwd=self.tmp_path / "hq", focus=False)
        self.assertEqual(up_res["action"], "started")
        self.assertEqual(herdr.created, ["factory-decisions"])
        self.assertTrue(any("decide --watch" in cmd for _pid, cmd in herdr.pane_runs))

        cli = _load_cli_module()
        p_watch = cli.build_parser().parse_args(["decide", "--watch", "--interval", "5"])
        self.assertTrue(p_watch.watch)
        self.assertEqual(p_watch.interval, 5.0)
        p_up = cli.build_parser().parse_args(["decide", "--up", "--no-focus"])
        self.assertTrue(p_up.up)
        self.assertTrue(p_up.no_focus)

    def test_standalone_decisions_tui_direct_option_hotkeys_and_fast_snapshot_flags(self) -> None:
        from lib.decisions_tui import (
            DecisionsTuiState,
            handle_decisions_key,
            hydrate_decisions_from_snapshot,
            render_decisions_tui_frame,
        )
        from lib.hq_snapshot import collect_hq_snapshot

        ledger = FactoryLedger(db_path=self.tmp_path / "fast-dec.db")
        ledger.create_lane(
            lane_id="kube-lvl47-kube-62erh",
            issue_id="kube-62erh",
            repo_root="/r/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path="/w/kube-62erh",
            branch="factory/kube-62erh",
            base_branch="main",
            base_sha="c" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.update_lane("kube-lvl47-kube-62erh", stage="deliver", status="NEEDS_USER", blocker_summary="Apply CNAME?")
        ledger.create_lane(
            lane_id="kube-lvl47-cleaned-old",
            issue_id="old-1",
            repo_root="/r/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path="/w/old-1",
            branch="factory/old-1",
            base_branch="main",
            base_sha="d" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.update_lane("kube-lvl47-cleaned-old", stage="done", status="CLEANED")
        al, _ = ledger.open_alert(
            dedupe_key="lane:kube-lvl47-kube-62erh:dns",
            title="Apply Gcore DNS CNAME",
            body="Options:\n1) Apply now\n2) Hold\nRecommended: Option 1",
            source="ceo_notify",
            lane_id="kube-lvl47-kube-62erh",
        )

        # Fast snapshot with beads_fn=None and active_only_lanes=True excludes CLEANED lanes and never calls beads.
        snap = collect_hq_snapshot(
            beads_fn=None,
            ledger=ledger,
            stats_with_fleet_fn=None,
            skills_with_fleet_fn=None,
            active_only_lanes=True,
        )
        self.assertEqual([ln["lane_id"] for ln in snap["lanes"]], ["kube-lvl47-kube-62erh"])
        self.assertEqual(len(snap["decisions"]), 1)

        # Standalone DecisionsTuiState renders without 8-tab bar and lets '2' pick Option 2 directly.
        state = DecisionsTuiState()
        hydrate_decisions_from_snapshot(state, snap, hq_machine="bay-claw")
        frame_txt = "\n".join(ln.text for ln in render_decisions_tui_frame(state, 110, 28))
        self.assertIn("FACTORY DECISIONS [HQ:bay-claw]", frame_txt)
        self.assertNotIn("[1] Beads", frame_txt)
        self.assertIn("Apply Gcore DNS CNAME", frame_txt)

        quit_flag, actions = handle_decisions_key(state, "2")
        self.assertFalse(quit_flag)
        self.assertTrue(state.composer_open)
        self.assertEqual(state.composer_selected_option, 1)
        for ch in "later":
            handle_decisions_key(state, ch)
        quit_flag, actions = handle_decisions_key(state, "\n")
        self.assertFalse(quit_flag)
        self.assertFalse(state.composer_open)
        self.assertIn("decision_action", actions)
        self.assertEqual(state.pending_decision_action, (al.alert_id, "kube-lvl47-kube-62erh", "2", "later"))

        cli = _load_cli_module()
        parsed_hs = cli.build_parser().parse_args(["hq-snapshot", "--no-beads", "--no-stats", "--no-skills", "--active-only"])
        self.assertTrue(parsed_hs.no_beads)
        self.assertTrue(parsed_hs.active_only)

        # Literal \n in alert bodies unescapes cleanly, bare "blocked" worker alert is enriched
        # from worktree blocker.json, and generic blocker alerts are suppressed by rich ceo_notify alerts.
        wt_enrich = self.tmp_path / "wt-enrich"
        fdir_e = wt_enrich / ".factory"
        fdir_e.mkdir(parents=True, exist_ok=True)
        write_json(
            fdir_e / "blocker.json",
            {
                "summary": "Missing Gcore DNS token on worker",
                "options": ["Close lane and file manual follow-up", "Hold until token applied"],
                "recommended": "Option 1",
            },
        )
        ledger.create_lane(
            lane_id="kube-lvl47-enrich",
            issue_id="enrich-1",
            repo_root="/r/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path=str(wt_enrich),
            branch="factory/enrich-1",
            base_branch="main",
            base_sha="e" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.update_lane("kube-lvl47-enrich", stage="deliver", status="NEEDS_USER", blocker_summary="blocked")
        ledger.open_alert(
            title="Factory decision needed: kube-lvl47-enrich",
            body="blocked",
            lane_id="kube-lvl47-enrich",
            source="blocker",
        )
        snap_enr = collect_hq_snapshot(
            beads_fn=None,
            ledger=ledger,
            stats_with_fleet_fn=None,
            skills_with_fleet_fn=None,
            active_only_lanes=True,
        )
        enr_item = next(d for d in snap_enr["decisions"] if d["lane_id"] == "kube-lvl47-enrich")
        self.assertIn("Missing Gcore DNS token", enr_item["body"])
        self.assertEqual([o["key"] for o in enr_item["options"]], ["1", "2"])
        self.assertEqual(enr_item["recommended_key"], "1")

        # Opening a rich ceo_notify alert (even with literal \n) supersedes the generic blocker alert.
        ledger.open_alert(
            title="Rich CEO escalation",
            body="Decision: Choose path\\nOptions:\\n1) Close now\\n2) Hold\\nRecommended: Option 1",
            lane_id="kube-lvl47-enrich",
            source="ceo_notify",
        )
        snap_dedup = collect_hq_snapshot(
            beads_fn=None,
            ledger=ledger,
            stats_with_fleet_fn=None,
            skills_with_fleet_fn=None,
            active_only_lanes=True,
        )
        enrich_items = [d for d in snap_dedup["decisions"] if d["lane_id"] == "kube-lvl47-enrich"]
        self.assertEqual(len(enrich_items), 1)
        self.assertEqual(enrich_items[0]["source"], "ceo_notify")
        self.assertNotIn("\\n", enrich_items[0]["body"])
        self.assertEqual([o["key"] for o in enrich_items[0]["options"]], ["1", "2"])

    def test_fast_hq_caches_event_limit_and_parallel_snapshot(self) -> None:
        from lib.beads import BeadIssue, collect_local_beads, repo_beads_fingerprint
        from lib.fleet import FleetConfig, FleetMachine, build_local_snapshot, collect_fleet_snapshots
        from lib.hq_snapshot import collect_hq_snapshot

        ledger = FactoryLedger(db_path=self.tmp_path / "perf.db")
        for i in range(15):
            ledger.record_event("test_evt", {"i": i})
        last_five = ledger.list_events(limit=5)
        self.assertEqual(len(last_five), 5)
        self.assertEqual([e.payload["i"] for e in last_five], [10, 11, 12, 13, 14])

        # Per-repo beads fingerprint cache hits when unchanged and invalidates on manifest update.
        repo = self.tmp_path / "cached-repo"
        manifest = repo / ".beads" / "embeddeddolt" / "cached-repo" / ".dolt" / "noms" / "manifest"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("v1", encoding="utf-8")
        fp1 = repo_beads_fingerprint(repo)
        self.assertTrue(bool(fp1))
        cache_file = self.tmp_path / "beads-cache.json"
        call_count = 0

        def fake_list(_repo: Path, *, limit: int = 0, timeout: float = 10.0):
            nonlocal call_count
            call_count += 1
            return (
                [BeadIssue(id=f"b-{call_count}", title="Task", status="open", repo="cached-repo", repo_path=str(repo))],
                {},
                None,
            )

        with mock.patch("lib.beads._list_repo_beads_with_closed", side_effect=fake_list):
            snap1 = collect_local_beads([repo], use_cache=True, cache_path=cache_file)
            snap2 = collect_local_beads([repo], use_cache=True, cache_path=cache_file)
            self.assertEqual(call_count, 1)
            self.assertEqual(snap1["issues"][0].id, "b-1")
            self.assertEqual(snap2["issues"][0].id, "b-1")

            # Read-only Dolt open rewrites manifest with identical bytes + newer mtime -> must still hit cache!
            os.utime(manifest, (time.time() + 10.0, time.time() + 10.0))
            self.assertEqual(repo_beads_fingerprint(repo), fp1)
            snap2b = collect_local_beads([repo], use_cache=True, cache_path=cache_file)
            self.assertEqual(call_count, 1)
            self.assertEqual(snap2b["issues"][0].id, "b-1")

            manifest.write_text("v2-changed", encoding="utf-8")
            fp2 = repo_beads_fingerprint(repo)
            self.assertNotEqual(fp1, fp2)
            snap3 = collect_local_beads([repo], use_cache=True, cache_path=cache_file)
            self.assertEqual(call_count, 2)
            self.assertEqual(snap3["issues"][0].id, "b-2")

        # Fleet snapshot disk cache merges sections and serves hits without invoking fetch_fn.
        fleet_cache = self.tmp_path / "fleet-cache.json"
        cfg = FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",))
        raw_core = build_local_snapshot(ledger, cfg=cfg, include_beads=False, include_tokens=False, include_skills=False)
        fleet_calls: list[list[str]] = []

        def fake_fleet_fetch(_m: str, argv: list[str], _t: float) -> dict[str, Any]:
            fleet_calls.append(list(argv))
            return dict(raw_core)

        snaps_live = collect_fleet_snapshots(
            cfg,
            include_beads=False,
            include_labeled=False,
            include_tokens=False,
            include_skills=False,
            machines_override=[FleetMachine(name="archlinux", state="connected")],
            fetch_fn=fake_fleet_fetch,
            max_cache_age_s=60.0,
            cache_path=fleet_cache,
        )
        self.assertEqual(len(fleet_calls), 1)
        self.assertTrue(snaps_live[0].ok)
        snaps_cached = collect_fleet_snapshots(
            cfg,
            include_beads=False,
            include_labeled=False,
            include_tokens=False,
            include_skills=False,
            machines_override=[FleetMachine(name="archlinux", state="connected")],
            fetch_fn=fake_fleet_fetch,
            max_cache_age_s=60.0,
            cache_path=fleet_cache,
        )
        self.assertEqual(len(fleet_calls), 1)
        self.assertTrue(snaps_cached[0].ok)

        # CLI parser accepts hq-snapshot --cached/--fresh and fleet snapshot --sync/--no-labeled.
        cli = _load_cli_module()
        p = cli.build_parser()
        a_hs = p.parse_args(["hq-snapshot", "--cached", "--no-beads"])
        self.assertTrue(a_hs.cached)
        self.assertFalse(a_hs.fresh)
        a_fl = p.parse_args(["fleet", "snapshot", "--no-labeled", "--sync"])
        self.assertTrue(a_fl.no_labeled)
        self.assertTrue(a_fl.sync)

        # Parallel collect_hq_snapshot runs beads + fleet concurrently.
        started: list[float] = []
        done: list[float] = []

        def slow_beads():
            started.append(time.monotonic())
            time.sleep(0.05)
            done.append(time.monotonic())
            return {"repos_scanned": 1, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}}

        def slow_fleet():
            started.append(time.monotonic())
            time.sleep(0.05)
            done.append(time.monotonic())
            return []

        t0 = time.monotonic()
        collect_hq_snapshot(beads_fn=slow_beads, fleet_snapshots_fn=slow_fleet, ledger=ledger)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.095)

    def test_proactive_busy_inbox_coalescing_and_human_decision_routing(self) -> None:
        from lib.controller import decision_target_agent
        from lib.decisions_tui import DecisionsTuiState, render_decisions_tui_frame
        from lib.hq_snapshot import collect_hq_snapshot
        from lib.proactive import ProactiveConfig

        self.assertEqual(decision_target_agent("proactive_notify", None), "proactive")
        self.assertEqual(decision_target_agent("proactive_timeout", ""), "proactive")
        self.assertEqual(decision_target_agent("proactive_notify", "lane-1"), "ceo")
        self.assertEqual(decision_target_agent("ceo_notify", ""), "ceo")

        ledger = FactoryLedger(db_path=self.tmp_path / "proactive-inbox.db")
        herdr = HerdrClient(dry_run=False)
        pro_cfg = ProactiveConfig(enabled=True)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            proactive_config=pro_cfg,
        )

        # Busy proactive agent queues and coalesces PROACTIVE_DIGEST packets without interrupting.
        ctl._last_collected_agents = [
            {"name": "ceo", "pane_id": "t37", "agent_status": "done"},
            {"name": "proactive", "pane_id": "t59", "agent_status": "working"},
        ]
        with mock.patch.object(herdr, "agent_prompt") as prompt_mock:
            r1 = ctl._dispatch_or_queue_proactive_message("PROACTIVE_DIGEST first", key="proactive_digest", priority=2)
            r2 = ctl._dispatch_or_queue_proactive_message("PROACTIVE_DIGEST fresher", key="proactive_digest", priority=2)
            self.assertTrue(r1["queued"])
            self.assertTrue(r2["queued"])
            self.assertEqual(len(ctl._proactive_inbox), 1)
            self.assertEqual(ctl._proactive_inbox["proactive_digest"]["message"], "PROACTIVE_DIGEST fresher")
            prompt_mock.assert_not_called()

        # Proactive manual_decision alert surfaces with target_agent="proactive" and queues when proactive is working.
        al, _ = ledger.open_alert(
            title="HostRebootPending on vas",
            body="Bead: ansible-99 (ansible)\nDecision: Reboot vas now?\nOptions:\n1) (Recommended) Schedule safe reboot\n2) Snooze 24h\nRecommended: Option 1",
            source="proactive_notify",
            issue_id="ansible-99",
            repo="ansible",
        )
        snap = collect_hq_snapshot(beads_fn=None, ledger=ledger, stats_with_fleet_fn=None, skills_with_fleet_fn=None)
        dec_item = next(d for d in snap["decisions"] if d["alert_id"] == al.alert_id)
        self.assertEqual(dec_item["target_agent"], "proactive")
        self.assertEqual([o["key"] for o in dec_item["options"]], ["1", "2"])

        # Decisions TUI renders the [PROACTIVE] target badge.
        tui_state = DecisionsTuiState(open_alerts=[al])
        rendered_txt = "\n".join(ln.text for ln in render_decisions_tui_frame(tui_state, 120, 30))
        self.assertIn("[PROACTIVE]", rendered_txt)
        self.assertIn("→ PROACTIVE", rendered_txt)

        busy_agents = [
            {"name": "ceo", "pane_id": "t37", "agent_status": "done"},
            {"name": "proactive", "pane_id": "t59", "agent_status": "working"},
        ]
        with (
            mock.patch.object(herdr, "agent_list", return_value=busy_agents),
            mock.patch.object(herdr, "agent_prompt") as prompt_mock,
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res = ctl.record_operator_decision(alert_id=al.alert_id, option="1", decision="proceed")
        self.assertEqual(res["target_agent"], "proactive")
        self.assertEqual(res["delivery"], "queued_for_watch")
        prompt_mock.assert_not_called()

        # Enqueue puts proactive HUMAN_DECISION into _proactive_inbox (NOT _ceo_inbox), priority -1 ahead of digest!
        self.assertEqual(ctl._enqueue_pending_human_decisions(), 1)
        self.assertEqual(len(ctl._ceo_inbox), 0)
        self.assertEqual(len(ctl._proactive_inbox), 2)

        sent: list[tuple[str, str]] = []
        with mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent.append((tgt, msg))):
            self.assertEqual(ctl._flush_proactive_inbox("working"), 0)
            flushed = ctl._flush_proactive_inbox("done")
        self.assertEqual(flushed, 2)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "proactive")
        lines = sent[0][1].splitlines()
        self.assertIn('"event": "HUMAN_DECISION"', lines[0])
        self.assertIn('"target_agent": "proactive"', lines[0])
        self.assertEqual(lines[1], "PROACTIVE_DIGEST fresher")
        self.assertEqual(ctl._enqueue_pending_human_decisions(), 0)

        # CLI parser accepts notify --source and decide --target-agent.
        cli = _load_cli_module()
        p = cli.build_parser()
        a_nt = p.parse_args(["notify", "Title", "--source", "proactive_notify", "--sound", "request"])
        self.assertEqual(a_nt.source, "proactive_notify")
        a_dec = p.parse_args(["decide", "alert-1", "--option", "1", "--target-agent", "proactive"])
        self.assertEqual(a_dec.target_agent, "proactive")

    def test_release_persistence_auto_heal_supersede_and_decisions_deploy_skip(self) -> None:
        from lib.decisions_tui import DecisionsTuiState, render_decisions_tui_frame
        from lib.hq_snapshot import collect_hq_snapshot
        from lib.releases import ReleaseWatcher, RolloutCheckResult, _overlay_pins_newer_than_tag

        # Semver + describe tag comparison for overlay auto-supersession.
        kust = "images:\n  - name: docker.butakov.su/library/scenario-writer-backend\n    newTag: v0.0.166\n"
        self.assertEqual(_overlay_pins_newer_than_tag(kust, ["scenario-writer-backend"], "v0.0.165"), "v0.0.166")
        self.assertIsNone(_overlay_pins_newer_than_tag(kust, ["scenario-writer-backend"], "v0.0.166"))
        self.assertIsNone(_overlay_pins_newer_than_tag(kust, ["scenario-writer-backend"], "v0.0.167"))

        ledger = FactoryLedger(db_path=self.tmp_path / "rel-persist.db")
        stage = {"name": "prod-bay", "cluster": "bay", "kustomization": "news-writer", "namespace": "news-writer", "overlay": "news-writer/overlays/prod", "images": ["news-writer-backend"]}
        rel_old = ledger.create_release(
            release_id="news-writer-old1",
            repo_root="/r/news-writer",
            repo_name="news-writer",
            commit_sha="a" * 40,
            tag="v0.2.130",
            status="await_deploy_approval",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )
        time.sleep(0.01)
        rel_new = ledger.create_release(
            release_id="news-writer-new2",
            repo_root="/r/news-writer",
            repo_name="news-writer",
            commit_sha="b" * 40,
            tag="v0.2.131",
            status="await_deploy_approval",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )

        # Older await_deploy_approval is auto-skipped when a newer green release exists.
        watcher = ReleaseWatcher(ledger, dry_run=True)
        sup = watcher._supersede_ci_failed_releases(
            ledger.list_releases(active_only=True),
            ledger.list_releases(active_only=False),
        )
        self.assertEqual([r.release_id for r in sup], [rel_old.release_id])
        self.assertEqual(ledger.get_release(rel_old.release_id).status, "skipped")
        self.assertEqual(ledger.get_release(rel_new.release_id).status, "await_deploy_approval")

        # rollout_failed auto-recovers to deployed on tick when verify_stage_rollout becomes ready.
        rel_fail = ledger.create_release(
            release_id="agent-school-fail1",
            repo_root="/r/agent-school",
            repo_name="agent-school",
            commit_sha="c" * 40,
            tag="v0.17.1-9-g7c67ae5",
            status="rollout_failed",
            ci_state="success",
            stages=[{"name": "agent-school-bay", "cluster": "bay", "kustomization": "agent-school", "namespace": "agent-school"}],
            deploy_mode="auto_watch",
        )
        watcher_live = ReleaseWatcher(ledger, dry_run=False)
        with mock.patch("lib.releases.verify_stage_rollout", return_value=RolloutCheckResult("ready", "bay/agent-school OK")):
            rec = watcher_live.tick_release(rel_fail)
        self.assertEqual(rec.status, "deployed")
        self.assertIsNone(rec.error_summary)

        # Remaining await_deploy_approval surfaces persistently in hq_snapshot + Decisions TUI with Deploy/Skip options.
        snap = collect_hq_snapshot(beads_fn=None, ledger=ledger, stats_with_fleet_fn=None, skills_with_fleet_fn=None)
        rel_dec = next(d for d in snap["decisions"] if d.get("release_id") == rel_new.release_id)
        self.assertEqual(rel_dec["kind"], "release")
        self.assertEqual(rel_dec["target_agent"], "deploy")
        self.assertEqual([o["key"] for o in rel_dec["options"]], ["1", "2"])
        self.assertEqual(rel_dec["recommended_key"], "1")

        tui_state = DecisionsTuiState(releases=[ledger.get_release(rel_new.release_id)])
        txt = "\n".join(ln.text for ln in render_decisions_tui_frame(tui_state, 120, 30))
        self.assertIn("[DEPLOY]", txt)
        self.assertIn("Deploy news-writer v0.2.131", txt)

        # Choosing Option 2 skips the release directly and records durable decision events.
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)
        res_skip = ctl.record_operator_decision(release_id=rel_new.release_id, option="2", decision="hold for tomorrow")
        self.assertEqual(res_skip["delivery"], "release_skip")
        self.assertEqual(ledger.get_release(rel_new.release_id).status, "skipped")

        # Choosing Option 1 on another release approves deploy via ReleaseWatcher.approve_deploy.
        rel_dep = ledger.create_release(
            release_id="news-backend-dep3",
            repo_root="/r/news-backend",
            repo_name="news-backend",
            commit_sha="d" * 40,
            tag="v1.2.1-10-ga42396e",
            status="await_deploy_approval",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )
        with mock.patch("lib.controller.ReleaseWatcher.approve_deploy", return_value=rel_dep) as approve_mock:
            res_dep = ctl.record_operator_decision(alert_id=rel_dep.release_id, option="1")
        self.assertEqual(res_dep["delivery"], "release_deploy")
        approve_mock.assert_called_once_with(rel_dep.release_id)


if __name__ == "__main__":
    unittest.main()
