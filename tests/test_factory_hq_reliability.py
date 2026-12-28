"""Tests for Factory HQ Phase 1 (rotation safety, wake fault-tolerance, replay race) & Phase 2 (auto-approve DONE, HELD state, CEO inbox, slim fleet polling)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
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
    _is_programmatic_ceo_prompt,
    _normalize_excerpt_for_hash,
    _strip_hc_prompt_wrapper,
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
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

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
        with (
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent_prompts.append(msg)),
        ):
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
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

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
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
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
        with (
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent.append(msg)),
        ):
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
        self.assertIn("⏸1 held", frame_txt)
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
        self.assertNotIn("1 Beads", frame_txt)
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

        barrier = threading.Barrier(2, timeout=5.0)

        def slow_beads():
            barrier.wait()
            return {"repos_scanned": 1, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}}

        def slow_fleet():
            barrier.wait()
            return []

        collect_hq_snapshot(beads_fn=slow_beads, fleet_snapshots_fn=slow_fleet, ledger=ledger)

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
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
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
        with (
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: sent.append((tgt, msg))),
        ):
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

    def test_jev_gates_11_12_semantic_dedupe_and_decision_readiness(self) -> None:
        from lib.jev_questions import DEFAULT_ACTIVE_GATES, FactoryJevRouter, load_jevgate

        self.assertTrue(DEFAULT_ACTIVE_GATES["semantic_dedupe"])
        self.assertTrue(DEFAULT_ACTIVE_GATES["decision_readiness"])
        jg = load_jevgate()

        class _FakeJev:
            def __init__(self, answers: dict[str, object]) -> None:
                self.answers = answers
                self.calls = 0

            def ask(self, _state: object, _qs: object, **_kw: object) -> dict[str, object]:
                self.calls += 1
                return self.answers

        # Gate 11: empty candidates short-circuits without calling Jev.
        fj_empty = _FakeJev({})
        router_empty = FactoryJevRouter(jev_client=fj_empty, sink=jg.NullSink(), active_gates={"semantic_dedupe": True})
        r0 = router_empty.gate11_semantic_dedupe(incoming={"title": "Bulwark 1.22"}, candidates={}, repo="kube-lvl47")
        self.assertFalse(r0.decision["is_duplicate"])
        self.assertEqual(fj_empty.calls, 0)

        # Gate 11: high-confidence Noul + Choice links to canonical_id.
        fj_dup = _FakeJev(
            {
                "is_same_underlying_issue": jg.Noul(0.92),
                "canonical_match": jg.Choice("kube-2qeto", {"kube-2qeto": 0.88, "kube-other": 0.12}, 0.85),
            }
        )
        router_dup = FactoryJevRouter(jev_client=fj_dup, sink=jg.NullSink(), active_gates={"semantic_dedupe": True})
        r1 = router_dup.gate11_semantic_dedupe(
            incoming={"title": "Upgrade Bulwark 1.19 to 1.22"},
            candidates={
                "kube-2qeto": {"title": "[kube/bay] New bulwark release line: 1.19.x → 1.22.x"},
                "kube-other": {"title": "[kube/bay] Flannel update 0.28.11"},
            },
            repo="kube-lvl47",
        )
        self.assertTrue(r1.decision["is_duplicate"])
        self.assertEqual(r1.decision["canonical_id"], "kube-2qeto")

        # Gate 11: unsure Noul fails safe (not duplicate).
        fj_unsure = _FakeJev(
            {
                "is_same_underlying_issue": jg.Noul(0.55),
                "canonical_match": jg.Choice("kube-2qeto", {"kube-2qeto": 0.90}, 0.85),
            }
        )
        router_unsure = FactoryJevRouter(jev_client=fj_unsure, sink=jg.NullSink(), active_gates={"semantic_dedupe": True})
        r2 = router_unsure.gate11_semantic_dedupe(
            incoming={"title": "Different task"},
            candidates={"kube-2qeto": {"title": "Bulwark"}},
            repo="kube-lvl47",
        )
        self.assertFalse(r2.decision["is_duplicate"])

        # Gate 12: deterministic fast-paths skip Jev; raw unverified backlog routes to proactive.
        fj_raw = _FakeJev(
            {
                "needs_human_judgment": jg.Noul(0.20),
                "has_clear_options_or_action": jg.Noul(0.15),
                "is_raw_unverified_backlog": jg.Noul(0.91),
            }
        )
        router_g12 = FactoryJevRouter(jev_client=fj_raw, sink=jg.NullSink(), active_gates={"decision_readiness": True})
        self.assertEqual(
            router_g12.gate12_decision_readiness(
                alert_id="a1", title="T", body="Options:\n1) Do A", source="proactive_notify", has_parsed_options=True
            ).decision["action"],
            "show_human",
        )
        self.assertEqual(
            router_g12.gate12_decision_readiness(
                alert_id="a2", title="T", body="No triage verdict", source="proactive_timeout"
            ).decision["action"],
            "route_to_proactive",
        )
        self.assertEqual(fj_raw.calls, 0)
        res_raw = router_g12.gate12_decision_readiness(
            alert_id="a3", title="Raw backlog dump", body="untriaged alert", source="kube_watch"
        )
        self.assertEqual(res_raw.decision["action"], "route_to_proactive")
        self.assertEqual(fj_raw.calls, 1)

    def test_upstream_canonical_dedupe_kube_watch_proactive_and_decisions(self) -> None:
        from lib.beads import BeadIssue
        from lib.hq_snapshot import build_pending_decisions
        from lib.kube_watch import KubeWatchConfig, KubeWatcher, collect_alertmanager_signals
        from lib.proactive import (
            ProactiveCandidate,
            ProactiveConfig,
            evaluate_proactive_tick,
            reconcile_proactive_proposals,
            reconcile_stale_alerts,
        )

        # 1) Overlapping Alertmanager rules (3 PVC rules + 2 Bulwark rules) collapse to 1 signal each.
        kube_repo = self.tmp_path / "kube-lvl47"
        kube_repo.mkdir()
        cfg_kw = KubeWatchConfig(
            enabled=True,
            kube_repo=str(kube_repo),
            clusters=("bay",),
            watch_alerts=True,
            watch_renovate=False,
            watch_cves=False,
            use_jev=True,
            use_flash=False,
            sync_dolt=False,
            auto_close_resolved_alerts=True,
        )
        am_payload = [
            {
                "labels": {"alertname": "PVCUsageHigh", "namespace": "forgejo", "persistentvolumeclaim": "forgejo-data-pvc", "severity": "warning"},
                "annotations": {"summary": "PVC forgejo/forgejo-data-pvc 85% full"},
            },
            {
                "labels": {"alertname": "ForgejoPVCUsageHigh", "namespace": "forgejo", "persistentvolumeclaim": "forgejo-data-pvc", "severity": "warning"},
                "annotations": {"summary": "Forgejo PVC high"},
            },
            {
                "labels": {"alertname": "PersistentVolumeFillingUp", "namespace": "forgejo", "persistentvolumeclaim": "forgejo-data-pvc", "severity": "warning"},
                "annotations": {"summary": "PersistentVolumeFillingUp forgejo-data-pvc"},
            },
            {
                "labels": {"alertname": "AppNewReleaseLineAvailable", "namespace": "monitoring", "app": "bulwark", "severity": "info"},
                "annotations": {"summary": "New bulwark release line: 1.19.x → 1.22.x"},
            },
            {
                "labels": {"alertname": "BulwarkNewReleaseLineAvailable", "namespace": "monitoring", "app": "bulwark", "severity": "info"},
                "annotations": {"summary": "New Bulwark release line available: 1.19.x → 1.22.x"},
            },
        ]
        sigs, ok_c, errs = collect_alertmanager_signals(
            cfg_kw,
            kubectl_runner=lambda _a: subprocess.CompletedProcess([], 0, stdout=json.dumps(am_payload), stderr=""),
        )
        self.assertEqual(ok_c, ["bay"])
        self.assertEqual(errs, [])
        self.assertEqual(len(sigs), 2)
        self.assertEqual({s.payload["alertname"] for s in sigs}, {"PersistentVolumeFillingUp", "AppNewReleaseLineAvailable"})

        # 2) KubeWatcher re-links triage `duplicate_of:<canon>` and Jev Gate 11 semantic duplicates instead of minting beads.
        ledger = FactoryLedger(db_path=self.tmp_path / "dedupe.db")
        ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:AppNewReleaseLineAvailable:monitoring:bulwark",
            source_type="version_freshness",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(kube_repo),
            title="[kube/bay] New bulwark release line: 1.19.x → 1.22.x",
            severity="info",
            bead_id="kube-closed-dup",
            triage_action="propose",
            status="open",
            now=1000.0,
        )
        ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-closed-dup",
            issue_id="kube-closed-dup",
            repo="kube-lvl47",
            verdict="stale",
            reason="Duplicate of kube-canon-bulwark",
            evidence="duplicate_of:kube-canon-bulwark",
            snooze_until=9999999999.0,
            now=1005.0,
        )
        open_beads = [
            BeadIssue(
                id="kube-canon-bulwark",
                title="[kube/bay] Upgrade Bulwark on bay",
                status="open",
                priority=3,
                repo="kube-lvl47",
                repo_path=str(kube_repo),
            ),
            BeadIssue(
                id="kube-forgejo-disk",
                title="Forgejo storage volume nearly full on bay",
                status="open",
                priority=2,
                description="forgejo-data-pvc at 85% capacity",
                repo="kube-lvl47",
                repo_path=str(kube_repo),
            ),
        ]

        class _FakeRouter:
            def gate11_semantic_dedupe(self, *, incoming, candidates, repo=""):
                if "forgejo-data-pvc" in str(incoming.get("title") or "").lower() or "forgejo" in str(incoming.get("summary") or "").lower():
                    return mock.Mock(
                        decision={"is_duplicate": True, "canonical_id": "kube-forgejo-disk", "reason": "jev_semantic_duplicate"},
                        to_dict=lambda: {"gate": "semantic_dedupe", "decision": {"is_duplicate": True, "canonical_id": "kube-forgejo-disk"}},
                    )
                return mock.Mock(decision={"is_duplicate": False, "canonical_id": ""}, to_dict=lambda: {})

            def gate8_kube_alert_triage(self, **_kw):
                return mock.Mock(decision={"action": "propose"}, to_dict=lambda: {})

        created_beads: list[str] = []
        kw = KubeWatcher(
            ledger,
            jev_router=_FakeRouter(),  # type: ignore[arg-type]
            kubectl_runner=lambda _a: subprocess.CompletedProcess([], 0, stdout=json.dumps(am_payload), stderr=""),
            list_open_beads_fn=lambda _rp: (list(open_beads), None),
            create_bead_fn=lambda _rp, title, **_kw: created_beads.append(title) or BeadIssue(id="kube-new", title=title, status="open", priority=2),
            now_fn=lambda: 2000.0,
        )
        tick_res = kw.tick(cfg_override=cfg_kw, force=True)
        self.assertEqual(created_beads, [])
        actions = {u["action"] for u in tick_res["updated"]}
        self.assertIn("triage_duplicate_linked", actions)
        self.assertIn("jev_semantic_deduped", actions)

        # 3) Proactive collapses duplicate-title candidates and re-nudges on timeout instead of dumping raw timeout alerts.
        cfg_p = ProactiveConfig(enabled=True, mode="propose", max_proposals_per_tick=5)
        c_dup1 = ProactiveCandidate(issue_id="kube-1", title="[kube/bay] New bulwark release line: 1.19.x → 1.22.x", priority=3, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        c_dup2 = ProactiveCandidate(issue_id="kube-2", title="[kube/bay] New Bulwark release line available: 1.19.x → 1.22.x", priority=3, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        plan = evaluate_proactive_tick(cfg_p, candidates=[c_dup1, c_dup2], lanes=[], now=3000.0)
        self.assertEqual(len(plan.proposals), 1)

        ledger.upsert_proactive_proposal(
            dedupe_key="kube-lvl47:kube-1",
            issue_id="kube-1",
            title=c_dup1.title,
            priority=3,
            repo="kube-lvl47",
            repo_path="/r/kube-lvl47",
            now=1000.0,
        )
        nudged: list[str] = []
        rec = reconcile_proactive_proposals(
            ledger=ledger,
            escalation_timeout_s=900.0,
            renudge_fn=lambda props: nudged.extend(p.issue_id for p in props) or True,
            now=2100.0,
        )
        self.assertEqual(nudged, ["kube-1"])
        self.assertEqual(len(rec["renudged"]), 1)
        self.assertEqual(rec["escalated"], [])
        self.assertEqual(ledger.list_alerts(open_only=True), [])

        # 4) build_pending_decisions dedupes cross-source/cross-title/timeout/active/closed alerts and record_operator_decision resolves siblings.
        al_raw, _ = ledger.open_alert(
            "[archlinux] [kube/bay] PersistentVolumeFillingUp (forgejo/forgejo-data-pvc)",
            body="Bead: kube-5ef8z (kube-lvl47)\nRaw alert",
            source="kube_watch",
            issue_id="kube-5ef8z",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:kube-5ef8z",
            now=2000.0,
        )
        al_rich, _ = ledger.open_alert(
            "Forgejo PVC forgejo-data-pvc 85.02% full on bay",
            body="Bead: kube-5ef8z (kube-lvl47)\nDecision: Remediate PVC?\nOptions:\n1) (Recommended) Raise ZFS refquota\n2) Cleanup",
            source="proactive_notify",
            issue_id="kube-5ef8z",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:forgejo-pvc",
            now=2010.0,
        )
        al_timeout, _ = ledger.open_alert(
            "[proactive] P3 kube-lvl47 kube-99: raw timeout",
            body="Bead: kube-99 (kube-lvl47)\nNo triage verdict recorded after 18m",
            source="proactive_timeout",
            issue_id="kube-99",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:kube-99",
            now=2020.0,
        )
        al_closed, _ = ledger.open_alert(
            "Already closed bead alert",
            body="Bead: kube-closed (kube-lvl47)\nOptions:\n1) Do A",
            source="proactive_notify",
            issue_id="kube-closed",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:kube-closed",
            now=2025.0,
        )
        decs = build_pending_decisions(
            alerts=[al_raw, al_rich, al_timeout, al_closed],
            lanes=[],
            releases=[],
            closed_issues={"kube-lvl47:kube-closed": "2026-12-12T16:00:00Z"},
        )
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["alert_id"], al_rich.alert_id)
        self.assertEqual(decs[0]["sibling_alert_ids"], [al_raw.alert_id])

        # reconcile_stale_alerts also resolves raw kube_watch superseded by proactive_notify.
        res_stale = reconcile_stale_alerts(ledger=ledger, lanes=[], triage_records=[], now=2030.0)
        self.assertTrue(any(r["alert_id"] == al_raw.alert_id and r["resolved_by"] == "superseded_by_rich_alert" for r in res_stale))

        # Deciding on one alert also resolves sibling open alerts for the same issue_id.
        al_sib, _ = ledger.open_alert(
            "Duplicate alert for kube-5ef8z",
            body="Bead: kube-5ef8z (kube-lvl47)",
            source="kube_watch",
            issue_id="kube-5ef8z",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:dup-5ef8z",
            now=2040.0,
        )
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)
        ctl.record_operator_decision(alert_id=al_rich.alert_id, option="1")
        remaining_ids = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertNotIn(al_rich.alert_id, remaining_ids)
        self.assertNotIn(al_sib.alert_id, remaining_ids)

    def test_release_describe_always_serialized_deploy_and_deploy_failed_recovery(self) -> None:
        from lib.releases import (
            QUEUED_DETAIL_PREFIX,
            ReleaseWatcher,
            RolloutCheckResult,
            resolve_release_tag,
        )

        # 1) Untagged repo resolves short SHA via `git describe --tags --always` for strategy="describe".
        untagged = self.tmp_path / "gov-tenders"
        untagged.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=untagged, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=untagged, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=untagged, check=True)
        (untagged / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=untagged, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=untagged, check=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=untagged, capture_output=True, text=True, check=True).stdout.strip()
        resolved_tag = resolve_release_tag(untagged, sha, strategy="describe")
        self.assertIsNotNone(resolved_tag)
        self.assertTrue(sha.startswith(str(resolved_tag)))

        # 2) approve_deploy queues instead of racing when another release has a live deploying PID.
        ledger = FactoryLedger(db_path=self.tmp_path / "rel-serial.db")
        stage = {"name": "lensignal-bay", "cluster": "bay", "kustomization": "lensignal", "namespace": "lensignal-news", "overlay": "news/overlays/lensignal", "images": ["news-backend"]}
        kube_dir = self.tmp_path / "kube-lvl47"
        (kube_dir / "news/overlays/lensignal").mkdir(parents=True)
        (kube_dir / "news/overlays/lensignal/kustomization.yaml").write_text(
            "images:\n  - name: docker.butakov.su/library/news-backend\n    newTag: v1.2.1-5-g88966e9\n",
            encoding="utf-8",
        )
        rel_act = ledger.create_release(
            release_id="news-writer-active",
            repo_root="/r/news-writer",
            repo_name="news-writer",
            commit_sha="a" * 40,
            tag="v0.2.131",
            status="deploying",
            stages=[stage],
            deploy_mode="manual",
        )
        ledger.update_release(rel_act.release_id, deploy_pid=os.getpid())
        rel_nb = ledger.create_release(
            release_id="news-backend-q",
            repo_root="/r/news-backend",
            repo_name="news-backend",
            commit_sha="b" * 40,
            tag="v1.2.1-10-ga42396e",
            status="await_deploy_approval",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )
        launched: list[str] = []
        watcher = ReleaseWatcher(
            ledger,
            kube_repo_override=kube_dir,
            deploy_launcher=lambda r, *_a: launched.append(r.release_id) or 999999,
            dry_run=False,
        )
        res_q = watcher.approve_deploy(rel_nb.release_id)
        self.assertEqual(res_q.status, "deploying")
        self.assertIsNone(res_q.deploy_pid)
        self.assertTrue((res_q.rollout_detail or "").startswith(QUEUED_DETAIL_PREFIX))
        self.assertEqual(launched, [])

        # 3) deploy_failed auto-recovers when kube-lvl47 overlay already pins rel.tag (PR merged before git fetch lock race).
        rel_df = ledger.create_release(
            release_id="news-backend-df",
            repo_root="/r/news-backend",
            repo_name="news-backend",
            commit_sha="c" * 40,
            tag="v1.2.1-10-ga42396e",
            status="deploy_failed",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )
        rel_df = ledger.update_release(rel_df.release_id, error_summary="cannot lock ref refs/remotes/origin/master")
        kust_pinned = "images:\n  - name: docker.butakov.su/library/news-backend\n    newTag: v1.2.1-10-ga42396e\n"
        with (
            mock.patch("lib.releases._read_overlay_kustomization", return_value=(kust_pinned, "9d86020f1234")),
            mock.patch("lib.releases.verify_stage_rollout", return_value=RolloutCheckResult("ready", "bay/lensignal OK")),
        ):
            rec = watcher.tick_release(rel_df)
        self.assertEqual(rec.status, "deployed")
        self.assertIsNone(rec.error_summary)

    def test_safe_reload_guard_and_persistent_work_autospawn(self) -> None:
        from lib.ledger import ProactiveTriageRecord
        from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick

        # 1) Safe reload fingerprint suppresses os.execv on transient broken edits and reloads once valid.
        cli = _load_cli_module()
        self.assertTrue(cli._reload_smoke_ok())
        state = {"fp": ("a", 1), "ok": False}
        smoke_calls = 0

        def _smoke() -> bool:
            nonlocal smoke_calls
            smoke_calls += 1
            return bool(state["ok"])

        safe_fp = cli._make_safe_reload_fingerprint_fn(raw_fp_fn=lambda: state["fp"], smoke_fn=_smoke)
        self.assertEqual(safe_fp(), ("a", 1))
        self.assertEqual(smoke_calls, 0)

        # Mid-edit broken source -> stays at initial fp; cached so repeated ticks don't re-run smoke check.
        state["fp"] = ("a", 2)
        self.assertEqual(safe_fp(), ("a", 1))
        self.assertEqual(safe_fp(), ("a", 1))
        self.assertEqual(smoke_calls, 1)

        # Valid edit arrives -> smoke passes -> returns new fp to trigger clean os.execv.
        state["fp"] = ("a", 3)
        state["ok"] = True
        self.assertEqual(safe_fp(), ("a", 3))
        self.assertEqual(smoke_calls, 2)

        # 2) Persistent idle-slot work autospawn fills remaining slots with verified P0-P2 work beads (easy_fix first).
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=2,
            auto_spawn_work=True,
            auto_spawn_work_max_priority=2,
        )
        c_easy = ProactiveCandidate(issue_id="k-easy", title="Easy fix", priority=2, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        c_work1 = ProactiveCandidate(issue_id="k-work1", title="Dedup rules", priority=2, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        c_work_dup = ProactiveCandidate(issue_id="k-work2", title="Dedup rules", priority=2, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        c_work_p3 = ProactiveCandidate(issue_id="k-p3", title="Low prio work", priority=3, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        c_manual = ProactiveCandidate(issue_id="k-man", title="Reboot host", priority=1, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47")
        triages = [
            ProactiveTriageRecord(dedupe_key="kube-lvl47:k-easy", issue_id="k-easy", repo="kube-lvl47", machine="", verdict="easy_fix", reason="easy", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=999999.0),
            ProactiveTriageRecord(dedupe_key="kube-lvl47:k-work1", issue_id="k-work1", repo="kube-lvl47", machine="", verdict="work", reason="real work", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=999999.0),
            ProactiveTriageRecord(dedupe_key="kube-lvl47:k-work2", issue_id="k-work2", repo="kube-lvl47", machine="", verdict="work", reason="dup work", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=999999.0),
            ProactiveTriageRecord(dedupe_key="kube-lvl47:k-p3", issue_id="k-p3", repo="kube-lvl47", machine="", verdict="work", reason="p3 work", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=999999.0),
            ProactiveTriageRecord(dedupe_key="kube-lvl47:k-man", issue_id="k-man", repo="kube-lvl47", machine="", verdict="manual_decision", reason="manual", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=999999.0),
        ]
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_manual, c_work_p3, c_work1, c_work_dup, c_easy],
            lanes=[],
            triage_records=triages,
            now=200.0,
        )
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["k-easy", "k-work1"])

    def test_remote_release_decision_resolution_and_duplicate_suppression(self) -> None:
        from lib.decisions_tui import DecisionsTuiState, pending_decisions
        from lib.fleet import FleetConfig, RemoteHostSnapshot
        from lib.ledger import ReleaseRecord

        ledger = FactoryLedger(db_path=self.tmp_path / "remote-rel-dec.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
        )
        remote_rel = ReleaseRecord(
            release_id="archlinux:government-tenders-fa9d1255",
            lane_id="archlinux:government-tenders-tenders-80m",
            issue_id="tenders-80m",
            repo_root="/home/linroot/code/government-tenders",
            repo_name="government-tenders",
            repo_slug="nevalions/government-tenders",
            base_branch="main",
            commit_sha="fa9d1255" + "0" * 32,
            pr_number=1,
            pr_url=None,
            tag="fa9d125",
            status="await_deploy_approval",
            ci_state="success",
            ci_checks={},
            failed_checks=[],
            risk_flags=[],
            stages=[{"name": "government-tenders-bay", "overlay": "government-tenders/overlays/prod", "images": ["government-tenders"]}],
            current_stage_idx=0,
            deploy_mode="manual",
            deploy_pid=None,
            deploy_log_path=None,
            kube_pr_number=None,
            kube_pr_url=None,
            kube_merge_sha=None,
            previous_pins={},
            rollback_cmd=None,
            rollout_detail="Ready",
            last_notified_key=None,
            error_summary=None,
            created_at=1000.0,
            updated_at=1000.0,
            completed_at=None,
            machine="archlinux",
        )
        remote_snap = RemoteHostSnapshot(
            machine="archlinux",
            host_name="archlinux",
            role="worker",
            state="connected",
            ok=True,
            releases=[remote_rel],
        )

        # Fresh controller (empty _fleet_snapshots) resolves remote release passed via alert_id and deploys on archlinux.
        remote_calls: list[tuple[str, list[str]]] = []
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[remote_snap]),
            mock.patch("lib.controller.run_remote_factory_json", side_effect=lambda m, a, **_kw: remote_calls.append((m, list(a))) or {}),
        ):
            res1 = ctl.record_operator_decision(alert_id="archlinux:government-tenders-fa9d1255", option="1")
            res2 = ctl.record_operator_decision(alert_id="archlinux:government-tenders-fa9d1255", option="1")

        self.assertEqual(res1["delivery"], "release_deploy")
        self.assertEqual(res1["target_agent"], "deploy")
        self.assertEqual(res1["release_id"], "archlinux:government-tenders-fa9d1255")
        self.assertEqual(remote_calls, [("archlinux", ["release", "deploy", "government-tenders-fa9d1255"])])
        # Second identical keypress within 30s is suppressed cleanly without recording a duplicate event!
        self.assertEqual(res2["delivery"], "duplicate_suppressed")
        self.assertEqual(res2["decision_id"], res1["decision_id"])
        hd_events = [e for e in ledger.list_events(limit=20) if e.kind == "human_decision"]
        self.assertEqual(len(hd_events), 1)

        # Decisions TUI hides recently handled release immediately even before stale fleet cache expires.
        tui_state = DecisionsTuiState(releases=[remote_rel], recently_handled_targets={remote_rel.release_id: time.time()})
        self.assertEqual(pending_decisions(tui_state), [])

    def test_gate11_high_choice_calibration_and_ephemeral_pod_normalization(self) -> None:
        from lib.jev_questions import FactoryJevRouter
        from lib.kube_watch import (
            KubeWatchConfig,
            canonical_alert_condition_key,
            collect_alertmanager_signals,
            normalize_k8s_ephemeral_target,
        )

        class _FakeNoul:
            def __init__(self, p: float) -> None:
                self.p = p

            def at(self, threshold: float) -> bool | None:
                if self.p >= threshold:
                    return True
                if (1.0 - self.p) >= threshold:
                    return False
                return None

        class _FakeChoice:
            def __init__(self, option: str, p: float) -> None:
                self.option = option
                self.p = p

            def at(self, threshold: float) -> str | None:
                return self.option if self.p >= threshold else None

        class _StubJev:
            def __init__(self, noul_p: float, choice_opt: str, choice_p: float) -> None:
                self.noul_p = noul_p
                self.choice_opt = choice_opt
                self.choice_p = choice_p

            def ask(self, _state, _qs, **_kw):
                return {
                    "is_same_underlying_issue": _FakeNoul(self.noul_p),
                    "canonical_match": _FakeChoice(self.choice_opt, self.choice_p),
                }

        cands = {"kube-l3kut": {"title": "[kube/bay] ForgejoNotReady (forgejo/forgejo-actions-refs-check-29951657-pxrkp)"}}
        inc = {"id": "kube-wked0", "title": "[kube/bay] ForgejoNotReady (forgejo/forgejo-actions-refs-check-29951657-vwkbd)"}

        r_high = FactoryJevRouter(
            jev_client=_StubJev(0.72, "kube-l3kut", 1.0),
            calibration_log=self.tmp_path / "cal1.jsonl",
        ).gate11_semantic_dedupe(incoming=inc, candidates=cands, repo="kube-lvl47", active_override=True)
        self.assertTrue(r_high.decision["is_duplicate"])
        self.assertEqual(r_high.decision["canonical_id"], "kube-l3kut")

        r_low_noul = FactoryJevRouter(
            jev_client=_StubJev(0.03, "kube-l3kut", 1.0),
            calibration_log=self.tmp_path / "cal2.jsonl",
        ).gate11_semantic_dedupe(incoming=inc, candidates=cands, repo="kube-lvl47", active_override=True)
        self.assertFalse(r_low_noul.decision["is_duplicate"])

        r_mid_choice = FactoryJevRouter(
            jev_client=_StubJev(0.72, "kube-l3kut", 0.80),
            calibration_log=self.tmp_path / "cal3.jsonl",
        ).gate11_semantic_dedupe(incoming=inc, candidates=cands, repo="kube-lvl47", active_override=True)
        self.assertFalse(r_mid_choice.decision["is_duplicate"])

        self.assertEqual(normalize_k8s_ephemeral_target("forgejo-actions-refs-check-29951657-vwkbd"), "forgejo-actions-refs-check")
        self.assertEqual(normalize_k8s_ephemeral_target("forgejo-actions-refs-check-29951657-pxrkp"), "forgejo-actions-refs-check")
        self.assertEqual(normalize_k8s_ephemeral_target("forgejo-fc9594865-hcwx9"), "forgejo")
        self.assertEqual(normalize_k8s_ephemeral_target("100.64.0.16:9100"), "100.64.0.16:9100")
        self.assertEqual(normalize_k8s_ephemeral_target("forgejo-data-pvc"), "forgejo-data-pvc")

        k_pvc1 = canonical_alert_condition_key(cluster="bay", alertname="KubePersistentVolumeFillingUp", namespace="forgejo", target="forgejo-data-pvc")
        k_pvc2 = canonical_alert_condition_key(cluster="bay", alertname="ForgejoPVCWillFillIn24h", namespace="forgejo", target="forgejo-data-pvc")
        k_pvc3 = canonical_alert_condition_key(cluster="bay", alertname="PVCWillFillIn24h", namespace="forgejo", target="forgejo-data-pvc")
        self.assertEqual(k_pvc1, "pvc_usage:bay:forgejo:forgejo-data-pvc")
        self.assertEqual(k_pvc1, k_pvc2)
        self.assertEqual(k_pvc1, k_pvc3)

        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.tmp_path), clusters=("bay",))
        raw_alerts = json.dumps([
            {
                "labels": {"alertname": "ForgejoNotReady", "severity": "warning", "namespace": "forgejo", "pod": "forgejo-actions-refs-check-29951657-vwkbd"},
                "annotations": {"summary": "Forgejo pod not ready"},
            },
            {
                "labels": {"alertname": "ForgejoNotReady", "severity": "warning", "namespace": "forgejo", "pod": "forgejo-actions-refs-check-29951657-pxrkp"},
                "annotations": {"summary": "Forgejo pod not ready"},
            },
            {
                "labels": {"alertname": "KubePersistentVolumeFillingUp", "severity": "warning", "namespace": "forgejo", "persistentvolumeclaim": "forgejo-data-pvc"},
                "annotations": {"summary": "PVC filling up"},
            },
            {
                "labels": {"alertname": "ForgejoPVCWillFillIn24h", "severity": "warning", "namespace": "forgejo", "persistentvolumeclaim": "forgejo-data-pvc"},
                "annotations": {"summary": "Forgejo PVC will fill in 24h"},
            },
        ])
        signals, ok_clusters, errs = collect_alertmanager_signals(
            cfg,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=raw_alerts, stderr=""),
        )
        self.assertEqual(ok_clusters, ["bay"])
        self.assertEqual(errs, [])
        self.assertEqual(len(signals), 2)
        self.assertEqual(sorted(s.payload["alertname"] for s in signals), ["ForgejoNotReady", "KubePersistentVolumeFillingUp"])

    def test_proactive_overflow_fills_1_arch_and_2_bay_from_shared_beads(self) -> None:
        from dataclasses import replace
        from lib.beads import BeadIssue
        from lib.fleet import RemoteHostSnapshot
        from lib.ledger import ProactiveTriageRecord
        from lib.proactive import (
            HostCapabilities,
            ProactiveConfig,
            evaluate_proactive_tick,
            gather_proactive_candidates,
            gather_proactive_host_issue_paths,
        )

        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=3,
            master_max_auto_lanes=2,
            worker_max_auto_lanes=1,
            master_spawn_policy="always",
            master_allow_repos=("kube-lvl47",),
            preferred_worker="archlinux",
            auto_spawn_work=True,
            auto_spawn_work_max_priority=2,
        )
        host_ok = HostCapabilities(
            host_name="bay-claw",
            capable=True,
            reasons=(),
            hc_reachable=True,
            tools={},
            free_ram_gb=12.0,
            free_disk_gb=80.0,
            cpu_count=4,
            forgejo_token_present=True,
            kube_contexts=("bay", "vas"),
            kube_watch_ready={"alerts": True, "renovate": True, "cves": True},
        )
        issue_ids = ("kube-w1", "kube-w2", "kube-w3", "kube-w4")
        local_beads = {
            "repo_paths": ["/home/linroot/code/kube-lvl47"],
            "issues": [
                BeadIssue(id=iid, title=f"Work item {iid}", status="open", priority=2, repo="kube-lvl47", repo_path="/home/linroot/code/kube-lvl47")
                for iid in issue_ids
            ],
        }
        remote_snap = RemoteHostSnapshot(
            machine="archlinux",
            host_name="archlinux",
            role="worker",
            state="connected",
            ok=True,
            beads_snapshot={
                "issues": [
                    BeadIssue(
                        id=iid,
                        title=f"Work item {iid}",
                        status="open",
                        priority=2,
                        repo="archlinux/kube-lvl47",
                        repo_path="archlinux:/home/linroot/code/kube-lvl47",
                    )
                    for iid in issue_ids
                ]
            },
        )
        cands = gather_proactive_candidates(
            local_beads,
            [remote_snap],
            labeled_reader=lambda _p, _l: [],
            preferred_worker="archlinux",
            prefer_remote=False,
        )
        local_paths, worker_paths = gather_proactive_host_issue_paths(local_beads, [remote_snap])
        triages = [
            ProactiveTriageRecord(
                dedupe_key=f"kube-lvl47:{iid}",
                issue_id=iid,
                repo="archlinux/kube-lvl47",
                machine="",
                verdict="work",
                reason="verified",
                evidence="ev",
                bead_updated_at="",
                triaged_at=100.0,
                snooze_until=999999.0,
            )
            for iid in issue_ids
        ]

        plan_empty = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            triage_records=triages,
            now=200.0,
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
            local_issue_paths=local_paths,
            worker_issue_paths=worker_paths,
        )
        self.assertEqual(len(plan_empty.spawn_actions), 3)
        self.assertEqual([c.machine for c in plan_empty.spawn_actions], ["archlinux", "", ""])
        self.assertEqual([c.repo_path for c in plan_empty.spawn_actions], [
            "archlinux:/home/linroot/code/kube-lvl47",
            "/home/linroot/code/kube-lvl47",
            "/home/linroot/code/kube-lvl47",
        ])

        ledger_ov = FactoryLedger(db_path=self.tmp_path / "ov-lanes.db")
        arch_busy = replace(
            ledger_ov.create_lane(
                lane_id="kube-lvl47-kube-active",
                issue_id="kube-active",
                repo_root="/home/linroot/code/kube-lvl47",
                repo_name="kube-lvl47",
                worktree_path="/w/a",
                branch="factory/kube-active",
                base_branch="master",
                base_sha="a" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="m",
            ),
            lane_id="archlinux:kube-lvl47-kube-active",
            stage="implement",
            status="RUN",
            machine="archlinux",
        )
        arch_cancelled_w1 = replace(
            ledger_ov.create_lane(
                lane_id="kube-lvl47-kube-w1",
                issue_id="kube-w1",
                repo_root="/home/linroot/code/kube-lvl47",
                repo_name="kube-lvl47",
                worktree_path="/w/c",
                branch="factory/kube-w1",
                base_branch="master",
                base_sha="a" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="m",
            ),
            lane_id="archlinux:kube-lvl47-kube-w1",
            stage="plan",
            status="CANCELLED",
            machine="archlinux",
        )
        plan_busy = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[arch_busy, arch_cancelled_w1],
            triage_records=triages,
            now=200.0,
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
            local_issue_paths=local_paths,
            worker_issue_paths=worker_paths,
        )
        self.assertEqual([(c.issue_id, c.machine) for c in plan_busy.spawn_actions], [("kube-w2", ""), ("kube-w3", "")])

        local_only_cands = gather_proactive_candidates(
            local_beads,
            [],
            labeled_reader=lambda _p, _l: [],
            preferred_worker="archlinux",
            prefer_remote=False,
        )
        plan_local_first = evaluate_proactive_tick(
            cfg,
            candidates=local_only_cands,
            lanes=[],
            triage_records=triages,
            now=200.0,
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
            local_issue_paths=local_paths,
            worker_issue_paths=worker_paths,
        )
        self.assertEqual([c.machine for c in plan_local_first.spawn_actions], ["archlinux", "", ""])

    def test_ceo_reply_isolated_across_processes_worker_relays_and_proactive_alerts(self) -> None:
        class _FakeHerdr:
            dry_run = False
            hc_binary = "hc"

            def __init__(self) -> None:
                self.ceo_status = "idle"
                self.ceo_read_text = ""
                self.prompts: list[tuple[str, str]] = []

            def agent_list(self):
                return [{"name": "ceo", "agent_status": self.ceo_status, "pane_id": "p-ceo"}]

            def agent_prompt(self, name: str, text: str, wait: bool = False):
                self.prompts.append((name, text))
                if name == "ceo":
                    self.ceo_status = "working"
                    self.ceo_read_text = f"> {text}\n"

            def agent_read(self, name: str, lines: int = 30) -> str:
                return self.ceo_read_text if name == "ceo" else ""

            def notification_show(self, *_a, **_kw) -> None:
                pass

            def workspace_report_metadata(self, *_a, **_kw) -> None:
                pass

        ledger = FactoryLedger(db_path=self.tmp_path / "ceo-reply-isolation.db")
        herdr = _FakeHerdr()
        ctl_watch = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=False)
        ctl_tui = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=False)

        al_ceo1, _ = ledger.open_alert("CEO decision 1", body="Options:\n1) Run\n2) Skip", source="ceo_notify")
        al_ceo2, _ = ledger.open_alert("CEO decision 2", body="Options:\n1) Patch\n2) Defer", source="ceo_notify")
        al_pro, _ = ledger.open_alert("Proactive host reboot", body="Options:\n1) Reboot\n2) Snooze", source="proactive_notify")

        ctl_watch._handle_ceo_state_transitions("p-ceo", "idle")

        # 1) Separate TUI process submits decision for al_ceo1 and prompts CEO directly.
        ctl_tui.record_operator_decision(alert_id=al_ceo1.alert_id, option="1")
        ctl_watch._handle_ceo_state_transitions("p-ceo", "working")
        open_after_tui = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertEqual(open_after_tui, {al_ceo2.alert_id, al_pro.alert_id})

        # 2) CEO returns to idle, then receives a worker hc-send FACTORY_EVENT relay (no local ceo_prompted row).
        herdr.ceo_status = "idle"
        ctl_watch._handle_ceo_state_transitions("p-ceo", "idle")
        herdr.ceo_read_text = '> FACTORY_EVENT {"event":"BLOCKED","lane_id":"archlinux:kube-1","machine":"archlinux"}\n\nThinking...\n>\n'
        herdr.ceo_status = "working"
        ctl_watch._handle_ceo_state_transitions("p-ceo", "working")
        open_after_relay = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertEqual(open_after_relay, {al_ceo2.alert_id, al_pro.alert_id})

        # 3) Genuine human reply in CEO pane resolves only ceo_notify (al_ceo2), never proactive_notify (al_pro).
        herdr.ceo_status = "idle"
        ctl_watch._handle_ceo_state_transitions("p-ceo", "idle")
        herdr.ceo_read_text = "> Please defer decision 2 until tonight\n\nWorking...\n>\n"
        herdr.ceo_status = "working"
        ctl_watch._handle_ceo_state_transitions("p-ceo", "working")
        open_after_human = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertEqual(open_after_human, {al_pro.alert_id})

    def test_hc_wrapped_programmatic_ceo_wakes_and_human_replies(self) -> None:
        self.assertEqual(
            _strip_hc_prompt_wrapper('\x1b[32m<hc from="t59">FACTORY_EVENT {"event":"DONE"}</hc>\x1b[0m'),
            'FACTORY_EVENT {"event":"DONE"}',
        )
        self.assertEqual(_strip_hc_prompt_wrapper('<hc from="t59"></hc>'), "")

        programmatic_samples = [
            '> <hc from="t59">FACTORY_EVENT {"event":"BLOCKED","lane_id":"archlinux:kube-1"}</hc>\n',
            '> <hc from="archlinux:t59">FACTORY_EVENT {"event":"BLOCKED","lane_id":"archlinux:kube-1"\n',
            '> <hc from="t59">FACTORY_EVENT{"event":"DONE"}</hc>\n',
            '> \x1b[38;5;114m<hc from="t59">FACTORY_EVENT {"event":"DONE"}</hc>\x1b[0m\n',
            '> <hc from="archlinux:t59">\n  FACTORY_EVENT {"event":"DONE"}</hc>\n',
            '> <hc from="archlinux:t59"\n>FACTORY_EVENT {"event":"DONE"}</hc>\n',
            '> <hc from="t59">FACTORY_EVENT\n',
            '> <hc from="t59">PROACTIVE_DIGEST {"items":[]}</hc>\n',
            '> <hc from="t59">PROACTIVE_DIGEST{"items":[]}</hc>\n',
            '> <hc from="t59">Load role instructions from /home/linroot/dotfiles/factory/.config/factory/prompts/ceo.md</hc>\n',
            '> <hc from="t59">Process these pending factory events immediately:\n  []</hc>\n',
            '> <hc from="t59">Continue handling the previous FACTORY_EVENT or pending queue items</hc>\n',
            '> Please check earlier status\n> <hc from="t59">FACTORY_EVENT {"event":"STALE"}</hc>\n',
        ]
        for sample in programmatic_samples:
            with self.subTest(programmatic=sample):
                self.assertTrue(_is_programmatic_ceo_prompt(sample))

        human_samples = [
            "> Please defer decision 2 until tonight\n",
            '> <hc from="t12">Please defer decision 2 until tonight</hc>\n',
            "> Please inspect FACTORY_EVENT logs\n",
            "> FACTORY_EVENT_FOO check\n",
            '> <hc from="t59"></hc>\n',
            '> <hc from="t59">FACTORY_EVENT {"event":"BLOCKED"}</hc>\n\nThinking...\n> Please defer decision 2 until tonight\n',
            "No prompt line at all\n",
        ]
        for sample in human_samples:
            with self.subTest(human=sample):
                self.assertFalse(_is_programmatic_ceo_prompt(sample))

        class _FakeHerdr:
            dry_run = False
            hc_binary = "hc"

            def __init__(self) -> None:
                self.ceo_read_text = ""
                self.raise_on_read = False

            def agent_read(self, name: str, lines: int = 30) -> str:
                if self.raise_on_read:
                    raise RuntimeError("pane gone")
                return self.ceo_read_text if name == "ceo" else ""

            def notification_show(self, *_a, **_kw) -> None:
                pass

            def workspace_report_metadata(self, *_a, **_kw) -> None:
                pass

        ledger = FactoryLedger(db_path=self.tmp_path / "hc-ceo-reply.db")
        herdr = _FakeHerdr()
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=False)

        al_ceo, _ = ledger.open_alert("CEO decision", body="Options:\n1) Run\n2) Hold", source="ceo_notify")
        al_pro, _ = ledger.open_alert("Proactive note", body="Reboot?", source="proactive_notify")

        ctl._handle_ceo_state_transitions("p-ceo", "idle")
        herdr.ceo_read_text = (
            '> <hc from="t59">FACTORY_EVENT {"event":"BLOCKED","lane_id":"archlinux:kube-1"}</hc>\n'
            "\nThinking...\n>\n"
        )
        ctl._handle_ceo_state_transitions("p-ceo", "working")
        open_alerts = {a.alert_id: a for a in ledger.list_alerts(open_only=True)}
        self.assertEqual(set(open_alerts.keys()), {al_ceo.alert_id, al_pro.alert_id})
        self.assertFalse(open_alerts[al_ceo.alert_id].resolved_by)

        ctl._handle_ceo_state_transitions("p-ceo", "idle")
        herdr.ceo_read_text = (
            '> <hc from="archlinux:t59">\n  FACTORY_EVENT {"event":"DONE","lane_id":"archlinux:kube-2"}</hc>\n'
            "\nThinking...\n>\n"
        )
        ctl._handle_ceo_state_transitions("p-ceo", "working")
        self.assertEqual(
            {a.alert_id for a in ledger.list_alerts(open_only=True)},
            {al_ceo.alert_id, al_pro.alert_id},
        )

        herdr.raise_on_read = True
        self.assertFalse(ctl._ceo_last_prompt_is_programmatic())
        herdr.raise_on_read = False
        herdr.ceo_read_text = "   \n  "
        self.assertFalse(ctl._ceo_last_prompt_is_programmatic())
        ctl_dry = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)
        herdr.ceo_read_text = '> <hc from="t59">FACTORY_EVENT {"event":"BLOCKED"}</hc>\n'
        self.assertFalse(ctl_dry._ceo_last_prompt_is_programmatic())

        ctl._handle_ceo_state_transitions("p-ceo", "idle")
        herdr.ceo_read_text = (
            '> <hc from="t59">FACTORY_EVENT {"event":"BLOCKED"}</hc>\n\n'
            "Thinking...\n"
            '> <hc from="t12">Please defer decision 2 until tonight</hc>\n\n'
            "Working...\n>\n"
        )
        ctl._handle_ceo_state_transitions("p-ceo", "working")
        self.assertEqual({a.alert_id for a in ledger.list_alerts(open_only=True)}, {al_pro.alert_id})
        resolved = [a for a in ledger.list_alerts(open_only=False) if a.alert_id == al_ceo.alert_id]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0].resolved_by, "ceo_reply")

    def test_deploy_failed_auto_resumes_transient_ship_and_escalates_exhausted_or_blocked(self) -> None:
        from lib.hq_snapshot import build_pending_decisions
        from lib.releases import (
            DEPLOY_AUTO_RETRY_COOLDOWN_S,
            DEPLOY_FAILED_ESCALATED_PREFIX,
            MAX_DEPLOY_AUTO_RETRIES,
            ReleaseWatcher,
            classify_deploy_failure_transient,
        )

        kube_repo = self.tmp_path / "kube-lvl47"
        wt = kube_repo / ".claude" / "worktrees" / "bump-government-tenders-prod-44fe9b4"
        (wt / "scripts").mkdir(parents=True)
        (wt / "scripts" / "ship.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        log_path = self.tmp_path / "gt-stage0.log"
        log_path.write_text(
            "\n".join(
                [
                    "[OK] gitleaks — no secrets detected.",
                    "[OK] semgrep — 0 findings.",
                    "[OK] trivy-fs — no HIGH/CRITICAL issues found.",
                    "[ship] POST repos/nevalions/kube-lvl47/pulls: HTTP 404 {\"message\":\"The target couldn't be found.\"}",
                    "[ship] could not open a PR for feature/bump-government-tenders-prod-44fe9b4; rerun ship.sh, it resumes",
                    f"       Fix, then: cd {wt} && bash scripts/ship.sh",
                ]
            ),
            encoding="utf-8",
        )
        ok_trans, reason = classify_deploy_failure_transient(f"bump-image.sh exited 1: Fix, then: cd {wt} && bash scripts/ship.sh", log_path.read_text(encoding="utf-8"))
        self.assertTrue(ok_trans, reason)

        ledger = FactoryLedger(db_path=self.tmp_path / "rel-autoretry.db")
        stage = {
            "name": "government-tenders-bay",
            "overlay": "government-tenders/overlays/prod",
            "images": ["government-tenders"],
            "cluster": "bay",
            "namespace": "government-tenders",
            "kustomization": "government-tenders",
        }
        rel = ledger.create_release(
            release_id="government-tenders-44fe9b40",
            repo_root="/r/government-tenders",
            repo_name="government-tenders",
            commit_sha="4" * 40,
            tag="44fe9b4",
            status="deploy_failed",
            ci_state="success",
            stages=[stage],
            deploy_mode="manual",
        )
        rel = ledger.update_release(
            rel.release_id,
            deploy_log_path=str(log_path),
            error_summary=f"bump-image.sh exited 1: Fix, then: cd {wt} && bash scripts/ship.sh",
        )
        ledger.record_event(
            "release_deploy_started",
            {"release_id": rel.release_id, "stage": "government-tenders-bay", "overlay": stage["overlay"]},
        )

        launched: list[tuple[str, Path]] = []
        watcher = ReleaseWatcher(
            ledger,
            herdr=HerdrClient(dry_run=True),
            kube_repo_override=kube_repo,
            deploy_launcher=lambda r, _s, cwd_path, _lp: launched.append((r.release_id, cwd_path)) or 7777,
        )
        unpinned = "images:\n  - name: docker.butakov.su/library/government-tenders\n    newTag: 3572a63\n"

        # 1) Within cooldown -> waits without launching or surfacing decision spam.
        with mock.patch("lib.releases._read_overlay_kustomization", return_value=(unpinned, "a" * 40)):
            r_cool = watcher.tick_release(rel)
        self.assertEqual(r_cool.status, "deploy_failed")
        self.assertEqual(launched, [])
        self.assertEqual(build_pending_decisions(lanes=[], releases=[r_cool], alerts=[]), [])

        # 2) Past cooldown -> cleans stale feature/bump-* branch/worktree and retries fresh bump-image.sh!
        with ledger._connect() as conn:
            conn.execute("UPDATE releases SET updated_at = ? WHERE release_id = ?", (time.time() - DEPLOY_AUTO_RETRY_COOLDOWN_S - 10.0, rel.release_id))
        rel_aged = ledger.get_release(rel.release_id)
        with mock.patch("lib.releases._read_overlay_kustomization", return_value=(unpinned, "a" * 40)):
            r_resumed = watcher.tick_release(rel_aged)
        self.assertEqual(r_resumed.status, "deploying")
        self.assertEqual(r_resumed.deploy_pid, 7777)
        self.assertIn("Auto-retrying bump-image.sh (1/2", r_resumed.rollout_detail or "")
        self.assertEqual(launched, [(rel.release_id, kube_repo)])

        # 3) Exhausting MAX_DEPLOY_AUTO_RETRIES escalates cleanly into Decisions with Retry / Skip options.
        for attempt in range(2, MAX_DEPLOY_AUTO_RETRIES + 1):
            ledger.record_event(
                "release_deploy_auto_retry",
                {"release_id": rel.release_id, "stage_idx": 0, "attempt": attempt, "mode": "fresh_bump_after_cleanup"},
            )
        rel_exh = ledger.update_release(rel.release_id, status="deploy_failed", deploy_pid=None, error_summary=f"bump-image.sh exited 1: Fix, then: cd {wt} && bash scripts/ship.sh")
        with mock.patch("lib.releases._read_overlay_kustomization", return_value=(unpinned, "a" * 40)):
            r_esc = watcher.tick_release(rel_exh)
        self.assertEqual(r_esc.status, "deploy_failed")
        self.assertTrue((r_esc.last_notified_key or "").startswith(DEPLOY_FAILED_ESCALATED_PREFIX))
        decs = build_pending_decisions(lanes=[], releases=[r_esc], alerts=[])
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["source"], "deploy_failed")
        self.assertEqual(decs[0]["target_agent"], "deploy")
        self.assertIn("Retry deploy 44fe9b4", decs[0]["options"][0]["label"])

        # 4) Stale feature/bump-* non-fast-forward is auto-retryable via fresh cleanup; non-bump branch is NOT retryable.
        ok_bump_nff, reason_bump_nff = classify_deploy_failure_transient(
            "git-freshness: BLOCKED: Non-fast-forward push blocked: refs/heads/feature/bump-government-tenders-prod-44fe9b4"
        )
        self.assertTrue(ok_bump_nff)
        self.assertEqual(reason_bump_nff, "stale_bump_branch_non_ff")
        ok_main_nff, reason_main_nff = classify_deploy_failure_transient(
            "git-freshness: BLOCKED: Non-fast-forward push blocked: refs/heads/master"
        )
        self.assertFalse(ok_main_nff)
        self.assertEqual(reason_main_nff, "non_fast_forward")

    def test_held_lanes_excluded_from_active_counters_close_workspaces_and_enforce_held_cap(self) -> None:
        from lib.dashboard import summarize_lane_statuses
        from lib.fleet import FleetConfig, RemoteHostSnapshot, format_fleet_status_text, resolve_max_held_lanes
        from lib.hq_snapshot import build_hq_snapshot
        from lib.ledger import LaneRecord
        from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick

        repo = self.tmp_path / "held-cap-repo"
        wt_dir = self.tmp_path / "held-cap-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "held-cap.db")
        herdr = HerdrClient(dry_run=True)
        closed_ws: list[str] = []

        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            max_lanes=2,
            max_held_lanes=2,
            dry_run=True,
        )

        # Spawn 2 lanes and assign mock workspace/pane handles + wiki lock.
        l1 = ctl.spawn(repo, "hc-1", title="Held lane 1", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        l2 = ctl.spawn(repo, "hc-2", title="Held lane 2", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(l1.lane_id, workspace_id="ws-hc1", brain_pane="p-b1", build_pane="p-u1")
        ledger.update_lane(l2.lane_id, workspace_id="ws-hc2", brain_pane="p-b2", build_pane="p-u2")
        ledger.acquire_lock("wiki", l1.lane_id)

        with mock.patch.object(herdr, "workspace_close", side_effect=lambda ws: closed_ws.append(ws)):
            held1 = ctl.hold_lane(l1.lane_id, reason="Awaiting decision 1")
            self.assertEqual(held1.status, "HELD")
            self.assertIsNone(held1.workspace_id)
            self.assertIsNone(held1.brain_pane)
            self.assertIsNone(held1.build_pane)
            self.assertTrue(Path(held1.worktree_path).exists())
            self.assertEqual(closed_ws, ["ws-hc1"])
            self.assertIsNone(ledger.lock_status("wiki"))

            # close_workspace=False keeps workspace open and is respected by auto-reap.
            held2 = ctl.hold_lane(l2.lane_id, reason="Awaiting decision 2", close_workspace=False)
            self.assertEqual(held2.status, "HELD")
            self.assertEqual(held2.workspace_id, "ws-hc2")
            self.assertTrue((held2.pipeline_meta or {}).get("hold", {}).get("keep_workspace"))
            ctl.process_all()
            self.assertEqual(ledger.get_lane(l2.lane_id).workspace_id, "ws-hc2")

            # Legacy HELD lane without keep_workspace gets its idle workspace auto-closed on tick.
            meta2 = dict(ledger.get_lane(l2.lane_id).pipeline_meta or {})
            meta2["hold"]["keep_workspace"] = False
            ledger.update_lane(l2.lane_id, pipeline_meta=meta2)
            ctl.process_all()
            reaped = ledger.get_lane(l2.lane_id)
            self.assertIsNone(reaped.workspace_id)
            self.assertIsNone(reaped.brain_pane)
            self.assertTrue(Path(reaped.worktree_path).exists())
            self.assertEqual(closed_ws, ["ws-hc1", "ws-hc2"])

        # Held lane cap (2/2) blocks new spawns even though active_lane_count() == 0!
        self.assertEqual(ledger.active_lane_count(), 0)
        self.assertEqual(ledger.held_lane_count(), 2)
        with self.assertRaises(RuntimeError) as ctx:
            ctl.spawn(repo, "hc-3", title="Blocked by held cap", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        self.assertIn("Held lane cap reached (2/2", str(ctx.exception))

        # Unholding emits workspace_closed hint and frees a held slot; resuming a HELD lane directly clears hold meta.
        unheld1 = ctl.unhold_lane(l1.lane_id, reason="operator_answered", wake_ceo=False)
        self.assertEqual(unheld1.status, "NEEDS_CEO")
        self.assertEqual(ledger.held_lane_count(), 1)
        self.assertEqual(ledger.active_lane_count(), 1)

        # Counters across fleet status, summarize_lane_statuses, hq_snapshot, and status_text exclude HELD from active.
        lanes_now = ledger.list_lanes(active_only=False)
        summary = summarize_lane_statuses(lanes_now)
        self.assertEqual(summary["active"], 1)
        self.assertEqual(summary["held"], 1)
        self.assertEqual(summary["waiting"], 1)  # only NEEDS_CEO, NOT double-counted with HELD

        remote_snap = RemoteHostSnapshot(
            machine="archlinux",
            state="connected",
            ok=True,
            role="worker",
            max_lanes=3,
            max_held_lanes=3,
            lanes=[
                LaneRecord(
                    lane_id="archlinux:demo-r1",
                    issue_id="r1",
                    repo_root="/tmp/r",
                    repo_name="demo",
                    worktree_path="/tmp/r-wt",
                    branch="factory/r1",
                    base_branch="main",
                    base_sha="0" * 40,
                    delivery_mode="push",
                    delivery_style="direct_main",
                    lane_count=2,
                    builder_model="m",
                    workspace_id=None,
                    orch_pane=None,
                    brain_pane=None,
                    build_pane=None,
                    pi_run_id=None,
                    stage="plan",
                    status="RUN",
                    repair_rounds=0,
                    finding_counts={},
                    ceo_wakes=0,
                    human_escalations=0,
                    jev_overrides=0,
                    first_pass_accept=None,
                    last_candidate_sha=None,
                    last_ceo_wake_key=None,
                    blocker_summary=None,
                    created_at=time.time(),
                    updated_at=time.time(),
                    completed_at=None,
                    machine="archlinux",
                ),
                LaneRecord(
                    lane_id="archlinux:demo-h1",
                    issue_id="h1",
                    repo_root="/tmp/r",
                    repo_name="demo",
                    worktree_path="/tmp/r-wt2",
                    branch="factory/h1",
                    base_branch="main",
                    base_sha="0" * 40,
                    delivery_mode="push",
                    delivery_style="direct_main",
                    lane_count=2,
                    builder_model="m",
                    workspace_id=None,
                    orch_pane=None,
                    brain_pane=None,
                    build_pane=None,
                    pi_run_id=None,
                    stage="plan",
                    status="HELD",
                    repair_rounds=0,
                    finding_counts={},
                    ceo_wakes=0,
                    human_escalations=0,
                    jev_overrides=0,
                    first_pass_accept=None,
                    last_candidate_sha=None,
                    last_ceo_wake_key=None,
                    blocker_summary="Held: waiting",
                    created_at=time.time(),
                    updated_at=time.time(),
                    completed_at=None,
                    machine="archlinux",
                ),
            ],
        )
        fleet_txt = format_fleet_status_text("bay-claw", "master", lanes_now, [], [remote_snap], local_max_lanes=2)
        self.assertIn("1/2", fleet_txt)
        self.assertIn("1 held", fleet_txt)
        self.assertIn("1/3", fleet_txt)
        self.assertNotIn("2/2", fleet_txt)

        hq_snap = build_hq_snapshot(
            beads_snapshot={"repos_scanned": 0, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}},
            lanes=lanes_now,
            releases=[],
            events=[],
            alerts=[],
            stats_report=None,
            max_lanes=2,
        )
        self.assertEqual(hq_snap["kpis"]["active_lanes"], 1)
        self.assertEqual(hq_snap["kpis"]["held_lanes"], 1)
        by_id = {ln["lane_id"]: ln for ln in hq_snap["lanes"]}
        self.assertTrue(by_id[l1.lane_id]["active"])
        self.assertFalse(by_id[l1.lane_id]["held"])
        self.assertFalse(by_id[l2.lane_id]["active"])
        self.assertTrue(by_id[l2.lane_id]["held"])

        status_txt = ctl.render_board()
        self.assertIn("(1/2 active, 1 held)", status_txt)

        # Proactive respects per-host held_lanes cap: skips capped master, still routes to worker below cap.
        cand = ProactiveCandidate(
            issue_id="new-1",
            title="Auto task",
            priority=1,
            status="open",
            repo="held-cap-repo",
            repo_path=str(repo),
            labels=("auto-factory",),
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=3,
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_max_auto_lanes=1,
            preferred_worker="archlinux",
        )
        plan_blocked_local = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[ledger.get_lane(l2.lane_id)],
            fleet_role="master",
            online_workers=(),
            local_max_held_lanes=1,
        )
        self.assertEqual(plan_blocked_local.spawn_actions, ())
        self.assertEqual(plan_blocked_local.held_lanes, 1)
        self.assertTrue(any("held_lanes_cap_reached" in str(s.get("reasons")) for s in plan_blocked_local.skipped_incapable))

        # resolve_max_held_lanes defaults to max(2, max_lanes) and supports 0 to disable.
        self.assertEqual(resolve_max_held_lanes(None, fleet_config=FleetConfig(max_lanes=2), max_lanes=2, env={}), 2)
        self.assertEqual(resolve_max_held_lanes(None, fleet_config=FleetConfig(max_lanes=1), max_lanes=1, env={}), 2)
        self.assertEqual(resolve_max_held_lanes(None, fleet_config=FleetConfig(max_lanes=4), max_lanes=4, env={}), 4)
        self.assertIsNone(resolve_max_held_lanes(0, fleet_config=FleetConfig(max_lanes=2), max_lanes=2, env={}))

    def test_watch_source_fingerprint_covers_lib_and_cooldown_retries(self) -> None:
        loader = importlib.machinery.SourceFileLoader("factory_ctl_reload_test", str(WORKTREE_ROOT / "factory/.local/bin/factory-ctl"))
        spec = importlib.util.spec_from_loader("factory_ctl_reload_test", loader)
        assert spec is not None
        fctl = importlib.util.module_from_spec(spec)
        loader.exec_module(fctl)

        fp = fctl._source_fingerprint()
        paths = {entry[0] for entry in fp}
        for name in ("deployments_tui.py", "decisions_tui.py", "hq_snapshot.py", "releases.py"):
            self.assertTrue(any(p.endswith(f"/{name}") for p in paths), f"missing {name} in fingerprint")
            matching = [e for e in fp if e[0].endswith(f"/{name}")]
            self.assertEqual(len(matching[0]), 5)

        # Cooldown retry after transient smoke failure
        clock = {"t": 100.0}
        fps = iter(["fp0", "fp1", "fp1", "fp1", "fp1"])
        smoke_calls = {"n": 0}
        smoke_results = iter([False, True])

        def _smoke() -> bool:
            smoke_calls["n"] += 1
            return next(smoke_results)

        safe_fn = fctl._make_safe_reload_fingerprint_fn(
            raw_fp_fn=lambda: next(fps),
            smoke_fn=_smoke,
            retry_after_s=60.0,
            monotonic_fn=lambda: clock["t"],
        )
        self.assertEqual(safe_fn(), "fp0")
        self.assertEqual(safe_fn(), "fp0")
        self.assertEqual(smoke_calls["n"], 1)
        clock["t"] = 120.0
        self.assertEqual(safe_fn(), "fp0")
        self.assertEqual(smoke_calls["n"], 1)
        clock["t"] = 161.0
        self.assertEqual(safe_fn(), "fp1")
        self.assertEqual(smoke_calls["n"], 2)

        # _exec_reload resolves script path even when sys.argv[0] is relative, and _run_deployments_watch uses it.
        exec_calls: list[tuple[str, list[str]]] = []
        with (
            mock.patch.object(fctl.sys, "argv", ["factory-ctl", "deployments", "--watch"]),
            mock.patch.object(fctl.os, "execv", side_effect=lambda exe, argv: exec_calls.append((exe, argv))),
        ):
            fctl._exec_reload()
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual(exec_calls[0][1][1], str(Path(fctl.__file__).resolve()))
        self.assertEqual(exec_calls[0][1][2:], ["deployments", "--watch"])

        with (
            mock.patch.object(fctl, "load_fleet_config", return_value=FleetConfig(role="master")),
            mock.patch.object(fctl, "run_deployments_tui", return_value="reload"),
            mock.patch.object(fctl, "_exec_reload", side_effect=SystemExit(99)) as exec_reload_mock,
        ):
            with self.assertRaises(SystemExit) as ctx:
                fctl._run_deployments_watch(mock.Mock(local=True, interval=1.0, db=None))
            self.assertEqual(ctx.exception.code, 99)
            exec_reload_mock.assert_called_once()

    def test_advance_lane_queues_durably_when_ceo_working_and_fresh_controller_delivers(self) -> None:
        repo = self.tmp_path / "demo-adv"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        db_path = self.tmp_path / "state.db"
        ledger = FactoryLedger(db_path=db_path)
        herdr = HerdrClient(dry_run=False)
        ctl_cli = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="standalone"),
            proactive_config=ProactiveConfig(enabled=False),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl_cli.spawn(repo, "adv-1", title="Advance while CEO working", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        write_json(
            Path(lane.worktree_path) / ".factory" / "blocker.json",
            {"stage": "plan", "summary": "Need CEO decision", "needs_human": False},
        )
        agents_working = [{"name": "ceo", "pane_id": "t37", "status": "working"}]
        with (
            mock.patch.object(herdr, "agent_list", return_value=agents_working),
            mock.patch.object(herdr, "agent_prompt") as prompt_mock,
            mock.patch.object(ctl_cli, "_publish_sidebar_stats"),
        ):
            updated = ctl_cli.advance_lane(lane.worktree_path)
        assert updated is not None
        self.assertEqual(updated.status, "NEEDS_CEO")
        self.assertEqual(updated.ceo_wake_pending, 1)
        self.assertIsNotNone(updated.last_ceo_wake_at)
        self.assertTrue(updated.last_ceo_wake_key)
        prompt_mock.assert_not_called()

        # Simulate a fresh FactoryController (watch process) rehydrating from SQLite once CEO is done.
        ledger2 = FactoryLedger(db_path=db_path)
        herdr2 = HerdrClient(dry_run=False)
        ctl_watch = FactoryController(
            ledger=ledger2,
            herdr=herdr2,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="standalone"),
            proactive_config=ProactiveConfig(enabled=False),
            dry_run=False,
        )
        sent_prompts: list[str] = []
        agents_done = [{"name": "ceo", "pane_id": "t37", "status": "done"}]
        with (
            mock.patch.object(herdr2, "agent_list", return_value=agents_done),
            mock.patch.object(herdr2, "agent_prompt", side_effect=lambda _t, msg, **_kw: sent_prompts.append(msg) or {"started": True}),
            mock.patch.object(ctl_watch, "_publish_sidebar_stats"),
            mock.patch.object(ctl_watch, "tick_wiki_hub"),
            mock.patch.object(ctl_watch, "tick_kube_watch"),
            mock.patch.object(ctl_watch, "tick_proactive", return_value={"skipped": True}),
            mock.patch.object(ctl_watch.releases, "tick_all"),
        ):
            ctl_watch.process_all()
        self.assertEqual(len(sent_prompts), 1)
        self.assertIn(lane.lane_id, sent_prompts[0])
        reloaded = ledger2.get_lane(lane.lane_id)
        assert reloaded is not None
        self.assertEqual(reloaded.ceo_wake_pending, 0)
        delivered_events = ledger2.list_events(lane_id=lane.lane_id, kind="ceo_wake_delivered")
        self.assertEqual(len(delivered_events), 1)

    def test_dispatch_and_flush_queue_when_agent_prompt_returns_not_started(self) -> None:
        repo = self.tmp_path / "demo-ns"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl.spawn(repo, "ns-1", title="Not started lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        lane = ledger.update_lane(lane.lane_id, status="NEEDS_CEO")
        pkt = {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan", "failure": "blocked"}
        with mock.patch.object(herdr, "agent_prompt", return_value={"started": False}):
            woke = ctl._wake_ceo(lane, "block:plan:ns1", pkt)
        self.assertTrue(woke)
        self.assertIn(lane.lane_id, ctl._ceo_inbox)
        self.assertEqual(ledger.get_lane(lane.lane_id).ceo_wake_pending, 1)

        with mock.patch.object(herdr, "agent_prompt", return_value={"started": False}):
            flushed = ctl._flush_ceo_inbox("done")
        self.assertEqual(flushed, 0)
        self.assertIn(lane.lane_id, ctl._ceo_inbox)
        self.assertEqual(ledger.get_lane(lane.lane_id).ceo_wake_pending, 1)

        with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}):
            flushed = ctl._flush_ceo_inbox("done")
        self.assertEqual(flushed, 1)
        self.assertNotIn(lane.lane_id, ctl._ceo_inbox)
        self.assertEqual(ledger.get_lane(lane.lane_id).ceo_wake_pending, 0)

    def test_process_all_serializes_multiple_ceo_wakes_in_single_tick(self) -> None:
        repo = self.tmp_path / "demo-ser"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane1 = ctl.spawn(repo, "ser-1", title="Lane 1", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane2 = ctl.spawn(repo, "ser-2", title="Lane 2", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        write_json(Path(lane1.worktree_path) / ".factory" / "blocker.json", {"stage": "plan", "summary": "b1", "needs_human": False})
        write_json(Path(lane2.worktree_path) / ".factory" / "blocker.json", {"stage": "plan", "summary": "b2", "needs_human": False})

        sent: list[str] = []
        agents_done = [{"name": "ceo", "pane_id": "t37", "status": "done"}]
        with (
            mock.patch.object(herdr, "agent_list", return_value=agents_done),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda _t, msg, **_kw: sent.append(msg) or {"started": True}),
            mock.patch.object(ctl, "_publish_sidebar_stats"),
            mock.patch.object(ctl, "tick_wiki_hub"),
            mock.patch.object(ctl, "tick_kube_watch"),
            mock.patch.object(ctl, "tick_proactive", return_value={"skipped": True}),
            mock.patch.object(ctl.releases, "tick_all"),
        ):
            ctl.process_all()
        self.assertEqual(len(sent), 1)
        l1 = ledger.get_lane(lane1.lane_id)
        l2 = ledger.get_lane(lane2.lane_id)
        assert l1 is not None and l2 is not None
        self.assertEqual(l1.ceo_wake_pending + l2.ceo_wake_pending, 1)

        with (
            mock.patch.object(herdr, "agent_list", return_value=agents_done),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda _t, msg, **_kw: sent.append(msg) or {"started": True}),
            mock.patch.object(ctl, "_publish_sidebar_stats"),
            mock.patch.object(ctl, "tick_wiki_hub"),
            mock.patch.object(ctl, "tick_kube_watch"),
            mock.patch.object(ctl, "tick_proactive", return_value={"skipped": True}),
            mock.patch.object(ctl.releases, "tick_all"),
        ):
            ctl.process_all()
        self.assertEqual(len(sent), 2)
        self.assertEqual(ledger.get_lane(lane1.lane_id).ceo_wake_pending, 0)
        self.assertEqual(ledger.get_lane(lane2.lane_id).ceo_wake_pending, 0)

    def test_flush_pending_ceo_session_replay_defers_on_working_and_requeues_on_not_started(self) -> None:
        repo = self.tmp_path / "demo-rep"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl.spawn(repo, "rep-1", title="Replay lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(lane.lane_id, status="NEEDS_CEO", last_ceo_wake_key="block:plan:rep")
        ctl._pending_ceo_session_replay = ("new-sid", "old-sid")
        from lib.fleet import RemoteHostSnapshot
        ctl._fleet_snapshots = [
            RemoteHostSnapshot(
                machine="worker-a",
                state="connected",
                ok=True,
                pending_ceo_packets=[{"event": "BLOCKED", "lane_id": "remote-1", "stage": "plan", "wake_key": "block:r1"}],
            )
        ]

        self.assertEqual(ctl._flush_pending_ceo_session_replay("working"), [])
        self.assertEqual(ctl._pending_ceo_session_replay, ("new-sid", "old-sid"))

        with mock.patch.object(herdr, "agent_prompt", return_value={"started": False}):
            self.assertEqual(ctl._flush_pending_ceo_session_replay("done"), [])
        self.assertEqual(ledger.list_events(kind="fleet_ceo_wake"), [])
        self.assertIn(lane.lane_id, ctl._ceo_inbox)
        self.assertIn("worker-a:remote-1", ctl._ceo_inbox)
        self.assertEqual(ledger.get_lane(lane.lane_id).ceo_wake_pending, 1)

    def test_stale_needs_ceo_retry_backoff_reset_and_escalation(self) -> None:
        repo = self.tmp_path / "demo-stale"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "state.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl.spawn(repo, "st-1", title="Stale NEEDS_CEO", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        now = time.time()
        lane = ledger.update_lane(
            lane.lane_id,
            status="NEEDS_CEO",
            last_ceo_wake_key="block:plan:st1",
            last_ceo_wake_at=now - 20.0,
            ceo_wakes=1,
            ceo_wake_retries=0,
            ceo_wake_pending=0,
            blocker_summary="waiting on ceo",
        )
        ledger.record_event(
            "ceo_wake",
            {"wake_key": "block:plan:st1", "packet": {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan"}},
            lane_id=lane.lane_id,
        )

        with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "2"}):
            # Skips when CEO is working or blocked.
            with mock.patch.object(herdr, "agent_prompt") as p_mock:
                res = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="working")
            p_mock.assert_not_called()
            self.assertEqual(res.ceo_wake_retries, 0)

            # Skips when ceo_wake_pending == 1.
            pending_lane = ledger.update_lane(lane.lane_id, ceo_wake_pending=1)
            with mock.patch.object(herdr, "agent_prompt") as p_mock:
                res = ctl._maybe_retry_stale_needs_ceo(pending_lane, ceo_status="done")
            p_mock.assert_not_called()
            lane = ledger.update_lane(lane.lane_id, ceo_wake_pending=0)

            # Skips when an open non-intake alert exists.
            alert, _ = ledger.open_alert("existing", body="b", lane_id=lane.lane_id, source="blocker")
            with mock.patch.object(herdr, "agent_prompt") as p_mock:
                res = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
            p_mock.assert_not_called()
            ledger.resolve_alerts(alert_id=alert.alert_id, resolved_by="test")

            # Retry 1 succeeds.
            sent: list[str] = []
            with mock.patch.object(herdr, "agent_prompt", side_effect=lambda _t, msg, **_kw: sent.append(msg) or {"started": True}):
                lane = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
            self.assertEqual(len(sent), 1)
            self.assertEqual(lane.ceo_wake_retries, 1)
            self.assertEqual(lane.ceo_wakes, 2)
            self.assertIn('"wake_retry": 1', sent[0])

            # Backoff window (20s for retry=1) blocks immediate retry 2.
            with mock.patch.object(herdr, "agent_prompt") as p_mock:
                res = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
            p_mock.assert_not_called()

            # After backoff elapses, retry 2 succeeds.
            lane = ledger.update_lane(lane.lane_id, last_ceo_wake_at=time.time() - 25.0)
            with mock.patch.object(herdr, "agent_prompt", side_effect=lambda _t, msg, **_kw: sent.append(msg) or {"started": True}):
                lane = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
            self.assertEqual(lane.ceo_wake_retries, 2)
            self.assertEqual(lane.ceo_wakes, 3)

            # Cap exhausted after final backoff -> escalate to NEEDS_USER + blocker alert + notification_show.
            lane = ledger.update_lane(lane.lane_id, last_ceo_wake_at=time.time() - 45.0)
            with (
                mock.patch.object(herdr, "agent_prompt") as p_mock,
                mock.patch.object(herdr, "notification_show") as notif_mock,
            ):
                lane = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
            p_mock.assert_not_called()
            notif_mock.assert_called_once()
            self.assertEqual(lane.status, "NEEDS_USER")
            self.assertEqual(lane.human_escalations, 1)
            open_alerts = ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
            self.assertEqual(len(open_alerts), 1)
            self.assertEqual(open_alerts[0].source, "blocker")

            # Resume resets retry counters.
            with (
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
                mock.patch.object(herdr, "agent_prompt", return_value={"started": True}),
            ):
                ctl.resume(lane.lane_id)
            resumed = ledger.get_lane(lane.lane_id)
            assert resumed is not None
            self.assertEqual(resumed.ceo_wake_retries, 0)
            self.assertEqual(resumed.ceo_wake_pending, 0)

    def test_legacy_sqlite_migration_adds_ceo_wake_columns_and_falls_back_to_event_ts(self) -> None:
        import sqlite3
        db_path = self.tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE lanes (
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
            """
        )
        now = time.time()
        conn.execute(
            "INSERT INTO lanes (lane_id, issue_id, repo_root, repo_name, worktree_path, branch, base_branch, base_sha, delivery_mode, delivery_style, lane_count, builder_model, stage, status, ceo_wakes, last_ceo_wake_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("leg-1", "leg-1", str(self.tmp_path), "demo", str(self.tmp_path), "factory/leg-1", "main", "abc", "deliver", "direct_squash", 2, "m", "plan", "NEEDS_CEO", 1, "block:plan:leg1", now - 600.0, now - 600.0),
        )
        conn.commit()
        conn.close()

        ledger = FactoryLedger(db_path=db_path)
        lane = ledger.get_lane("leg-1")
        assert lane is not None
        self.assertIsNone(lane.last_ceo_wake_at)
        self.assertEqual(lane.ceo_wake_retries, 0)
        self.assertEqual(lane.ceo_wake_pending, 0)
        ledger.record_event(
            "ceo_wake",
            {"wake_key": "block:plan:leg1", "packet": {"event": "BLOCKED", "lane_id": "leg-1", "stage": "plan"}},
            lane_id="leg-1",
        )
        with sqlite3.connect(str(db_path)) as c2:
            c2.execute("UPDATE events SET created_at = ? WHERE lane_id = 'leg-1'", (now - 30.0,))
            c2.commit()

        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="standalone"),
            dry_run=False,
        )
        with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "2"}):
            with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}) as p_mock:
                retried = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
        p_mock.assert_called_once()
        self.assertEqual(retried.ceo_wake_retries, 1)

    def test_deferred_stale_retry_survives_restart_and_advances_retry_counter_on_flush(self) -> None:
        repo = self.tmp_path / "demo-def-retry"
        wt_dir = self.tmp_path / "worktrees"
        _init_git_repo(repo)
        db_path = self.tmp_path / "state.db"
        ledger = FactoryLedger(db_path=db_path)
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="standalone"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            lane = ctl.spawn(repo, "dr-1", title="Deferred stale retry", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        lane = ledger.update_lane(
            lane.lane_id,
            status="NEEDS_CEO",
            last_ceo_wake_key="block:plan:dr1",
            last_ceo_wake_at=time.time() - 25.0,
            ceo_wakes=1,
            ceo_wake_retries=0,
            ceo_wake_pending=0,
        )
        ledger.record_event(
            "ceo_wake",
            {"wake_key": "block:plan:dr1", "packet": {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan"}},
            lane_id=lane.lane_id,
        )

        with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "2"}):
            with mock.patch.object(herdr, "agent_prompt", return_value={"started": False}):
                deferred = ctl._maybe_retry_stale_needs_ceo(lane, ceo_status="done")
        self.assertEqual(deferred.ceo_wake_pending, 1)
        self.assertEqual(deferred.ceo_wake_retries, 0)

        # Fresh controller rehydrates deferred retry_pkt (including wake_retry=1) and flushes it.
        ledger2 = FactoryLedger(db_path=db_path)
        herdr2 = HerdrClient(dry_run=False)
        ctl2 = FactoryController(
            ledger=ledger2,
            herdr=herdr2,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="standalone"),
            dry_run=False,
        )
        ctl2._rehydrate_pending_ceo_wakes()
        self.assertIn(lane.lane_id, ctl2._ceo_inbox)
        self.assertEqual(ctl2._ceo_inbox[lane.lane_id]["packet"].get("wake_retry"), 1)
        with mock.patch.object(herdr2, "agent_prompt", return_value={"started": True}):
            flushed = ctl2._flush_ceo_inbox("done")
        self.assertEqual(flushed, 1)
        after = ledger2.get_lane(lane.lane_id)
        assert after is not None
        self.assertEqual(after.ceo_wake_pending, 0)
        self.assertEqual(after.ceo_wake_retries, 1)
        self.assertEqual(after.ceo_wakes, 2)

    def test_is_agy_pane_idle_with_background_task_cases(self) -> None:
        from lib.controller import is_agy_pane_idle_with_background_task

        bar = "─" * 60
        idle_bg = (
            "Waiting on task-425 to finish.\n"
            f"{bar}\n"
            ">\n"
            f"{bar}\n"
            "  ● [12:06:13] systemctl --user start openclaw-gateway.service running\n"
            f"{bar}\n"
            "factory | Gemini Neon (High) | [auto] tasks:1 | [▓▓▓▓▓░░░░░] 616k/1048k | Σ 375k | 5h [░░░░░] 12% ↻2h46m\n"
        )
        self.assertTrue(is_agy_pane_idle_with_background_task(idle_bg))

        # Narrow pane with "↓ 1 more" background task overflow.
        idle_narrow = (
            "Waiting for task-39.\n"
            "─────────────────────────\n"
            ">\n"
            "─────────────────────────\n"
            "  ● [12:04:57] .. running\n"
            "  ↓ 1 more\n"
            "─────────────────────────\n"
            "[▓░░░░░░░░░] 171k/1048k |\n"
        )
        self.assertTrue(is_agy_pane_idle_with_background_task(idle_narrow))

        # Subagent idle at empty prompt.
        idle_sub = (
            "Checking repo state.\n"
            f"{bar}\n"
            "> \n"
            f"{bar}\n"
            "factory | Gemini Helium (Medium) | [auto] sub:1 | 120k/1048k\n"
        )
        self.assertTrue(is_agy_pane_idle_with_background_task(idle_sub))

        # ANSI wrapped idle pane.
        self.assertTrue(is_agy_pane_idle_with_background_task(f"\x1b[32m{idle_bg}\x1b[0m"))

        # Reject empty/None.
        self.assertFalse(is_agy_pane_idle_with_background_task(""))
        self.assertFalse(is_agy_pane_idle_with_background_task(None))

        # Reject active streaming (esc to cancel or braille spinner).
        self.assertFalse(
            is_agy_pane_idle_with_background_task(idle_bg + "─── esc to cancel ───\n")
        )
        self.assertFalse(
            is_agy_pane_idle_with_background_task("⠋ Thinking...\n" + idle_bg)
        )

        # Reject blocked dialogs (permission, question, trust, legacy).
        self.assertFalse(
            is_agy_pane_idle_with_background_task(idle_bg + "↑/↓ navigate · tab amend\n")
        )
        self.assertFalse(
            is_agy_pane_idle_with_background_task(idle_bg + "↑/↓ navigate · esc skip\n")
        )
        self.assertFalse(
            is_agy_pane_idle_with_background_task(
                f"{bar}\n>\n{bar}\nDo you trust the contents of this project?\nYes, I trust this folder\nenter confirm\n"
            )
        )
        self.assertFalse(
            is_agy_pane_idle_with_background_task(
                "Requesting permission for: rm -rf /\nDo you want to proceed?\n" + idle_bg
            )
        )

        # Reject non-empty user draft or multiline draft.
        self.assertFalse(
            is_agy_pane_idle_with_background_task(idle_bg.replace("\n>\n", "\n> wait stop\n"))
        )
        self.assertFalse(
            is_agy_pane_idle_with_background_task(idle_bg.replace(f"\n>\n{bar}\n", "\n>\nsecond draft line\n"))
        )

        # Reject idle prompt without any background task/subagent indicator.
        idle_plain = (
            "Ready.\n"
            f"{bar}\n"
            ">\n"
            f"{bar}\n"
            "factory | Gemini Neon (High) | [auto] | 120k/1048k\n"
        )
        self.assertFalse(is_agy_pane_idle_with_background_task(idle_plain))

        # Reject Eligibility Check widget in footer.
        self.assertFalse(
            is_agy_pane_idle_with_background_task(
                f"{bar}\n>\n{bar}\n⚠ Eligibility Check failed\nfactory | [auto] tasks:1 | 120k/1048k\n"
            )
        )

    def test_human_decision_flushes_when_agy_idle_with_background_task(self) -> None:
        from lib.proactive import ProactiveConfig

        bar = "─" * 60
        idle_bg_pane = (
            "Waiting on background task.\n"
            f"{bar}\n"
            ">\n"
            f"{bar}\n"
            "  ● [12:06:13] systemctl --user start openclaw-gateway.service running\n"
            f"{bar}\n"
            "factory | Gemini Neon (High) | [auto] tasks:1 | 616k/1048k\n"
        )
        ledger = FactoryLedger(db_path=self.tmp_path / "bg-dec.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            proactive_config=ProactiveConfig(enabled=True),
        )
        al1, _ = ledger.open_alert("Portal decision", body="Options:\n1) Persist\n2) Manual", source="ceo_notify")
        ceo_agents = [{"name": "ceo", "pane_id": "t37", "agent_status": "working", "kind": "antigravity"}]
        with (
            mock.patch.object(herdr, "agent_list", return_value=ceo_agents),
            mock.patch.object(herdr, "agent_read", return_value=idle_bg_pane),
            mock.patch.object(herdr, "agent_prompt", return_value={"started": True}) as prompt_mock,
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res1 = ctl.record_operator_decision(alert_id=al1.alert_id, option="1", decision="persist")
        self.assertEqual(res1["delivery"], "sent_to_ceo")
        prompt_mock.assert_called_once()
        deliv_evs = [
            e
            for e in ledger.list_events(kind="human_decision_delivered")
            if e.payload.get("decision_id") == res1["decision_id"]
        ]
        self.assertEqual(len(deliv_evs), 1)
        self.assertTrue(deliv_evs[0].payload.get("bg_task_override"))

        # Non-AGY agent kind must NOT override working status.
        al_claude, _ = ledger.open_alert("Claude decision", body="Options:\n1) Yes", source="ceo_notify")
        claude_agents = [{"name": "ceo", "pane_id": "t37", "agent_status": "working", "kind": "claude"}]
        with (
            mock.patch.object(herdr, "agent_list", return_value=claude_agents),
            mock.patch.object(herdr, "agent_read", return_value=idle_bg_pane),
            mock.patch.object(herdr, "agent_prompt") as prompt_mock,
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res_claude = ctl.record_operator_decision(alert_id=al_claude.alert_id, option="1", decision="yes")
        self.assertEqual(res_claude["delivery"], "queued_for_watch")
        prompt_mock.assert_not_called()

        # _flush_ceo_inbox("working") flushes ONLY HUMAN_DECISION, leaving BLOCKED queued.
        ctl._last_collected_agents = ceo_agents
        ctl._enqueue_ceo_packet({"event": "BLOCKED", "lane_id": "lane-1"}, lane_id="lane-1", wake_key="b1")
        ctl._enqueue_pending_human_decisions()
        sent_ceo: list[str] = []
        with (
            mock.patch.object(herdr, "agent_read", return_value=idle_bg_pane),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: (sent_ceo.append(msg), {"started": True})[1]),
        ):
            flushed = ctl._flush_ceo_inbox("working")
        self.assertEqual(flushed, 1)
        self.assertEqual(len(sent_ceo), 1)
        self.assertIn(res_claude["decision_id"], sent_ceo[0])
        self.assertNotIn('"event": "BLOCKED"', sent_ceo[0])
        self.assertIn("lane-1", ctl._ceo_inbox)

        # _flush_proactive_inbox("working") flushes ONLY decision entries when idle with bg task.
        al_pro, _ = ledger.open_alert("Proactive dec", body="Options:\n1) Run", source="proactive_notify")
        with (
            mock.patch.object(herdr, "agent_list", return_value=[{"name": "proactive", "pane_id": "t59", "agent_status": "working"}]),
            mock.patch.object(herdr, "agent_read", return_value="⠋ Thinking..."),
            mock.patch.object(herdr, "agent_prompt"),
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res_pro = ctl.record_operator_decision(alert_id=al_pro.alert_id, option="1", decision="run")
        self.assertEqual(res_pro["delivery"], "queued_for_watch")
        ctl._enqueue_proactive_message("proactive_digest", "PROACTIVE_DIGEST later", priority=2)
        ctl._enqueue_pending_human_decisions()
        sent_pro: list[str] = []
        with (
            mock.patch.object(herdr, "agent_read", return_value=idle_bg_pane),
            mock.patch.object(herdr, "agent_prompt", side_effect=lambda tgt, msg, **kw: (sent_pro.append(msg), {"started": True})[1]),
        ):
            flushed_pro = ctl._flush_proactive_inbox("working")
        self.assertEqual(flushed_pro, 1)
        self.assertIn(res_pro["decision_id"], sent_pro[0])
        self.assertNotIn("PROACTIVE_DIGEST later", sent_pro[0])
        self.assertIn("proactive_digest", ctl._proactive_inbox)

    def test_human_decision_not_started_dedupe_and_retention(self) -> None:
        from lib.proactive import ProactiveConfig

        ledger = FactoryLedger(db_path=self.tmp_path / "dec-safe.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            proactive_config=ProactiveConfig(enabled=True),
        )
        # Primary agent_prompt returns started=False -> stays queued, NO delivered event recorded.
        al1, _ = ledger.open_alert("NS primary", body="Options:\n1) Go", source="ceo_notify")
        with (
            mock.patch.object(herdr, "agent_list", return_value=[{"name": "ceo", "pane_id": "t37", "agent_status": "done"}]),
            mock.patch.object(herdr, "agent_prompt", return_value={"started": False}),
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res1 = ctl.record_operator_decision(alert_id=al1.alert_id, option="1", decision="go")
        self.assertEqual(res1["delivery"], "queued_for_watch")
        self.assertEqual(ledger.list_events(kind="human_decision_delivered"), [])

        # Proactive->CEO fallback returns ok=False -> stays queued, NO delivered event recorded.
        al_fb, _ = ledger.open_alert("NS fallback", body="Options:\n1) Go", source="proactive_notify")
        with (
            mock.patch.object(herdr, "agent_list", return_value=[]),
            mock.patch.object(herdr, "agent_prompt", side_effect=[HerdrError("missing", returncode=1, stderr=""), {"ok": False}]),
            mock.patch.object(herdr, "is_inside_herdr", return_value=False),
        ):
            res_fb = ctl.record_operator_decision(alert_id=al_fb.alert_id, option="1", decision="go")
        self.assertEqual(res_fb["delivery"], "queued_for_watch")
        self.assertEqual(ledger.list_events(kind="human_decision_delivered"), [])

        # Cross-process dedupe: delivered event recorded between enqueue and flush drops packet without re-sending.
        ctl._enqueue_pending_human_decisions()
        self.assertIn(f"decision:{res1['decision_id']}", ctl._ceo_inbox)
        self.assertIn(f"decision:{res_fb['decision_id']}", ctl._proactive_inbox)
        ledger.record_event("human_decision_delivered", {"decision_id": res1["decision_id"], "via": "direct"})
        with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}) as prompt_mock:
            self.assertEqual(ctl._flush_ceo_inbox("done"), 0)
        prompt_mock.assert_not_called()
        self.assertNotIn(f"decision:{res1['decision_id']}", ctl._ceo_inbox)
        with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}) as prompt_mock:
            self.assertEqual(ctl._flush_proactive_inbox("done"), 1)
        prompt_mock.assert_called_once()
        self.assertIn(res_fb["decision_id"], prompt_mock.call_args.args[1])

        # >24h retention: 3-day-old undelivered decision is still collected within 7-day window.
        old_ts = time.time() - (3 * 86_400.0)
        with ledger._connect() as conn:
            conn.execute(
                "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    None,
                    "human_decision",
                    json.dumps(
                        {
                            "decision_id": "dec-old-3d",
                            "target_agent": "ceo",
                            "notify_ceo": True,
                            "title": "Weekend decision",
                            "decision": "proceed",
                        }
                    ),
                    old_ts,
                ),
            )
            conn.commit()
        pending_ids = [d["decision_id"] for d in ctl._collect_undelivered_human_decisions()]
        self.assertIn("dec-old-3d", pending_ids)

    def _spawn_local_only_done_lane(
        self,
        ctl: FactoryController,
        ledger: FactoryLedger,
        repo: Path,
        wt_dir: Path,
        issue_id: str,
        *,
        candidate_sha: str = "cand-sha",
    ):
        lane = ctl.spawn(repo, issue_id, title=f"Local {issue_id}", requested_mode="local-only", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        ledger.update_lane(
            lane.lane_id,
            stage="done",
            status="DONE",
            completed_at=time.time() - 600.0,
            last_candidate_sha=candidate_sha,
            brain_pane=f"p-brain-{issue_id}",
        )
        return ledger.get_lane(lane.lane_id)

    def test_local_only_readonly_done_with_bead_closed_auto_cleans(self) -> None:
        repo = self.tmp_path / "lo-clean-repo"
        wt_dir = self.tmp_path / "lo-clean-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "lo-clean.db")
        herdr = HerdrClient(dry_run=True)
        audit_calls = {"count": 0}

        def _forbid_audit(*_a, **_kw):
            audit_calls["count"] += 1
            return {"verdict": "HOLD", "reason": "should_not_run"}

        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True, cleanup_auditor=_forbid_audit)
        lane = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-1")
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)
        write_json(fdir / "bead_closed.json", {"status": "closed", "issue_id": "lo-1"})

        with mock.patch.object(herdr, "notification_show") as notify_mock:
            updated = ctl._process_done_cleanup(lane, agent_statuses={lane.brain_pane: "done"})

        self.assertEqual(updated.status, "CLEANED")
        self.assertFalse(wt.exists())
        self.assertEqual(audit_calls["count"], 0)
        branches = subprocess.run(["git", "branch", "--list", lane.branch], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(branches, "")
        self.assertTrue(any(ev.kind == "local_only_cleanup_approved" for ev in ledger.list_events(lane_id=lane.lane_id)))
        notify_mock.assert_called_once()

    def test_local_only_done_respects_working_panes_close_bead_grace_and_wiki_lock(self) -> None:
        repo = self.tmp_path / "lo-grace-repo"
        wt_dir = self.tmp_path / "lo-grace-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "lo-grace.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        lane = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-grace")
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)
        write_json(fdir / "closeout.json", {"status": "done", "honcho": "Persisted"})

        ledger.acquire_lock("wiki", lane.lane_id)
        kept = ctl._process_done_cleanup(lane, agent_statuses={lane.brain_pane: "done"})
        self.assertEqual(kept.status, "DONE")
        self.assertTrue(wt.exists())
        ledger.release_lock("wiki", lane.lane_id)

        kept = ctl._process_done_cleanup(lane, agent_statuses={lane.brain_pane: "working"})
        self.assertEqual(kept.status, "DONE")
        self.assertTrue(wt.exists())
        self.assertFalse((fdir / "hq_approved.json").exists())

        with mock.patch.object(herdr, "agent_prompt") as prompt_mock:
            kept = ctl._process_done_cleanup(lane, agent_statuses={lane.brain_pane: "done"})
        self.assertEqual(kept.status, "DONE")
        self.assertTrue(wt.exists())
        self.assertTrue((fdir / "hq_approved.json").is_file())
        prompt_mock.assert_called_once()

        kept = ctl._process_done_cleanup(lane, agent_statuses={lane.brain_pane: "done"})
        self.assertEqual(kept.status, "DONE")
        self.assertTrue(wt.exists())

        hq_doc = json.loads((fdir / "hq_approved.json").read_text(encoding="utf-8"))
        hq_doc["approved_at"] = time.time() - 300.0
        write_json(fdir / "hq_approved.json", hq_doc)
        cleaned = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id), agent_statuses={lane.brain_pane: "done"})
        self.assertEqual(cleaned.status, "CLEANED")
        self.assertFalse(wt.exists())

        lane_nolive = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-nolive")
        wt2 = Path(lane_nolive.worktree_path)
        write_json(factory_dir(wt2) / "closeout.json", {"status": "skipped"})
        cleaned2 = ctl._process_done_cleanup(lane_nolive, agent_statuses={})
        self.assertEqual(cleaned2.status, "CLEANED")
        self.assertFalse(wt2.exists())

    def test_local_only_dirty_or_unmerged_done_is_always_preserved(self) -> None:
        repo = self.tmp_path / "lo-dirty-repo"
        wt_dir = self.tmp_path / "lo-dirty-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "lo-dirty.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        lane_untracked = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-untracked")
        wt_u = Path(lane_untracked.worktree_path)
        (wt_u / "docs").mkdir(parents=True, exist_ok=True)
        (wt_u / "docs" / "research-dotfiles-3p2.md").write_text("# Draft\n", encoding="utf-8")
        write_json(factory_dir(wt_u) / "hq_approved.json", {"approved": True, "approved_at": 1.0})
        write_json(factory_dir(wt_u) / "bead_closed.json", {"status": "closed"})
        self.assertFalse(ctl._is_clean_auto_approvable_done(lane_untracked, delivery=None, closeout={"status": "done"}, honcho_failed=False, wiki_enqueue_info={}))
        self.assertEqual(ctl._process_done_cleanup(lane_untracked).status, "DONE")
        self.assertTrue(wt_u.exists())

        lane_mod = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-mod")
        wt_m = Path(lane_mod.worktree_path)
        (wt_m / "README.md").write_text("# edited\n", encoding="utf-8")
        write_json(factory_dir(wt_m) / "hq_approved.json", {"approved": True, "approved_at": 1.0})
        write_json(factory_dir(wt_m) / "bead_closed.json", {"status": "closed"})
        self.assertFalse(ctl._is_clean_auto_approvable_done(lane_mod, delivery=None, closeout={"status": "done"}, honcho_failed=False, wiki_enqueue_info={}))
        self.assertEqual(ctl._process_done_cleanup(lane_mod).status, "DONE")
        self.assertTrue(wt_m.exists())

        lane_commit = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-commit")
        wt_c = Path(lane_commit.worktree_path)
        (wt_c / "draft.txt").write_text("unmerged commit\n", encoding="utf-8")
        subprocess.run(["git", "add", "draft.txt"], cwd=str(wt_c), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "wip: research"], cwd=str(wt_c), check=True, capture_output=True)
        write_json(factory_dir(wt_c) / "hq_approved.json", {"approved": True, "approved_at": 1.0})
        write_json(factory_dir(wt_c) / "bead_closed.json", {"status": "closed"})
        self.assertFalse(ctl._is_clean_auto_approvable_done(lane_commit, delivery=None, closeout={"status": "done"}, honcho_failed=False, wiki_enqueue_info={}))
        self.assertEqual(ctl._process_done_cleanup(lane_commit).status, "DONE")
        self.assertTrue(wt_c.exists())

    def test_local_only_pending_ceo_packet_and_auto_approve_guardrails(self) -> None:
        repo = self.tmp_path / "lo-pkt-repo"
        wt_dir = self.tmp_path / "lo-pkt-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "lo-pkt.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        lane_dirty = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-dirty")
        (Path(lane_dirty.worktree_path) / "notes.md").write_text("draft\n", encoding="utf-8")
        pkt_dirty = ctl._build_pending_ceo_packet_for_lane(lane_dirty)
        self.assertIsNotNone(pkt_dirty)
        self.assertEqual(pkt_dirty["event"], "DONE")
        self.assertFalse(pkt_dirty["worktree_clean"])
        self.assertEqual(pkt_dirty["local_changes_reason"], "dirty_worktree")
        self.assertIn("notes.md", pkt_dirty["dirty_files"])

        lane_open = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-open")
        pkt_open = ctl._build_pending_ceo_packet_for_lane(lane_open)
        self.assertIsNotNone(pkt_open)
        self.assertTrue(pkt_open["worktree_clean"])
        self.assertFalse(pkt_open["bead_closed"])
        self.assertEqual(ctl._process_done_cleanup(lane_open).status, "DONE")

        lane_sup = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-sup")
        write_json(factory_dir(lane_sup.worktree_path) / "bead_closed.json", {"status": "closed"})
        self.assertIsNone(ctl._build_pending_ceo_packet_for_lane(lane_sup))

        lane_sup_co = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-sup-co")
        write_json(factory_dir(lane_sup_co.worktree_path) / "closeout.json", {"status": "done", "honcho": "ok"})
        self.assertIsNone(ctl._build_pending_ceo_packet_for_lane(lane_sup_co))

        lane_honcho = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-honcho")
        write_json(factory_dir(lane_honcho.worktree_path) / "closeout.json", {"status": "done", "honcho": "failed: timeout"})
        self.assertFalse(ctl._is_clean_auto_approvable_done(lane_honcho, delivery=None, closeout={"status": "done", "honcho": "failed: timeout"}, honcho_failed=True, wiki_enqueue_info={}))
        pkt_honcho = ctl._build_pending_ceo_packet_for_lane(lane_honcho)
        self.assertIsNotNone(pkt_honcho)
        self.assertIn("honcho_error", pkt_honcho)

        lane_alert = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-pkt-alert")
        write_json(factory_dir(lane_alert.worktree_path) / "closeout.json", {"status": "done", "honcho": "ok"})
        ledger.open_alert("Unexpected failure", body="boom", source="blocker", lane_id=lane_alert.lane_id)
        self.assertFalse(ctl._is_clean_auto_approvable_done(lane_alert, delivery=None, closeout={"status": "done"}, honcho_failed=False, wiki_enqueue_info={}))

        lane_review_dirty = ctl.spawn(repo, "lo-rev-dirty", title="Review dirty", requested_mode="local-only", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        wt_rd = Path(lane_review_dirty.worktree_path)
        fdir_rd = factory_dir(wt_rd)
        (wt_rd / "draft.md").write_text("local edit\n", encoding="utf-8")
        (fdir_rd / "review.md").write_text("VERDICT: PASS\ncandidate_sha256: sha-rd\n", encoding="utf-8")
        ledger.update_lane(lane_review_dirty.lane_id, stage="review", status="RUN", last_candidate_sha="sha-rd")
        with mock.patch.object(ctl, "_wake_ceo") as wake_mock:
            res_rd = ctl.process_lane(ledger.get_lane(lane_review_dirty.lane_id))
        self.assertEqual(res_rd.stage, "done")
        self.assertEqual(res_rd.status, "DONE")
        self.assertFalse((fdir_rd / "hq_approved.json").exists())
        wake_mock.assert_called_once()
        self.assertFalse(wake_mock.call_args.args[2]["worktree_clean"])
        self.assertEqual(wake_mock.call_args.args[2]["local_changes_reason"], "dirty_worktree")

        lane_review_clean = ctl.spawn(repo, "lo-rev-clean", title="Review clean", requested_mode="local-only", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        fdir_rc = factory_dir(lane_review_clean.worktree_path)
        write_json(fdir_rc / "closeout.json", {"status": "done", "honcho": "ok"})
        (fdir_rc / "review.md").write_text("VERDICT: PASS\ncandidate_sha256: sha-rc\n", encoding="utf-8")
        ledger.update_lane(lane_review_clean.lane_id, stage="review", status="RUN", last_candidate_sha="sha-rc")
        with mock.patch.object(ctl, "_wake_ceo") as wake_mock:
            res_rc = ctl.process_lane(ledger.get_lane(lane_review_clean.lane_id))
        self.assertEqual(res_rc.stage, "done")
        self.assertEqual(res_rc.status, "DONE")
        self.assertTrue((fdir_rc / "hq_approved.json").is_file())
        wake_mock.assert_not_called()

    def test_local_only_approve_done_suppresses_duplicate_close_bead_nudge(self) -> None:
        repo = self.tmp_path / "lo-nudge-repo"
        wt_dir = self.tmp_path / "lo-nudge-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "lo-nudge.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        lane_closed = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-closed")
        fdir_closed = factory_dir(lane_closed.worktree_path)
        write_json(fdir_closed / "bead_closed.json", {"status": "closed", "issue_id": "lo-closed"})
        with mock.patch.object(herdr, "agent_prompt") as prompt_mock:
            res_closed = ctl.approve_done(lane_closed.lane_id)
        self.assertTrue(res_closed["approved"])
        self.assertTrue(res_closed["bead_closed"])
        self.assertIsNone(res_closed["nudged"])
        prompt_mock.assert_not_called()
        doc_closed = json.loads((fdir_closed / "hq_approved.json").read_text(encoding="utf-8"))
        self.assertFalse(doc_closed["close_bead_nudged"])
        self.assertTrue(doc_closed["bead_closed"])

        lane_open = self._spawn_local_only_done_lane(ctl, ledger, repo, wt_dir, "lo-open")
        fdir_open = factory_dir(lane_open.worktree_path)
        with mock.patch.object(herdr, "agent_prompt") as prompt_mock:
            res_open = ctl.approve_done(lane_open.lane_id)
        self.assertTrue(res_open["approved"])
        self.assertFalse(res_open["bead_closed"])
        self.assertEqual(res_open["nudged"], f"brain-{lane_open.lane_id}")
        prompt_mock.assert_called_once()
        doc_open = json.loads((fdir_open / "hq_approved.json").read_text(encoding="utf-8"))
        self.assertTrue(doc_open["close_bead_nudged"])
        self.assertFalse(doc_open["bead_closed"])

    def test_deliver_lane_does_not_use_local_only_cleanup_shortcut(self) -> None:
        repo = self.tmp_path / "deliv-parity-repo"
        wt_dir = self.tmp_path / "deliv-parity-wt"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "deliv-parity.db")
        herdr = HerdrClient(dry_run=True)
        ctl = FactoryController(ledger=ledger, herdr=herdr, prompts_dir=PROMPTS_DIR, dry_run=True)

        lane = ctl.spawn(repo, "dl-1", title="Deliver parity", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)
        ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)
        write_json(fdir / "bead_closed.json", {"status": "closed", "issue_id": "dl-1"})

        with mock.patch.object(ctl, "_process_local_only_done_cleanup") as local_mock:
            res = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
        local_mock.assert_not_called()
        self.assertEqual(res.status, "DONE")
        self.assertTrue(wt.exists())

    def test_remote_lane_progress_preserves_done_stage_ceo_notify_until_cleaned(self) -> None:
        from lib.fleet import RemoteHostSnapshot
        from lib.ledger import LaneRecord

        tmp = self.tmp_path / "remote-alert-persist"
        tmp.mkdir()
        ledger = FactoryLedger(tmp / "state.db")
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)

        now = time.time()
        done_lane = LaneRecord(
            lane_id="archlinux:ansible-ppyu",
            issue_id="ansible-ppyu",
            repo_root="/home/linroot/ansible",
            repo_name="ansible",
            worktree_path="/home/linroot/.herdr/worktrees/ansible-ppyu",
            branch="factory/ansible-ppyu",
            base_branch="main",
            base_sha="a" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=3,
            builder_model="gemini-helium-high",
            workspace_id="ws-ppyu",
            orch_pane="p1",
            brain_pane="p2",
            build_pane="p3",
            pi_run_id=None,
            stage="done",
            status="DONE",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=1,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=True,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=now - 3600.0,
            updated_at=now + 60.0,
            completed_at=now - 600.0,
        )
        run_lane = LaneRecord(
            lane_id="archlinux:repo-run1",
            issue_id="repo-run1",
            repo_root="/home/linroot/code/repo",
            repo_name="repo",
            worktree_path="/home/linroot/.herdr/worktrees/repo-run1",
            branch="factory/repo-run1",
            base_branch="main",
            base_sha="b" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-helium-high",
            workspace_id="ws-run1",
            orch_pane=None,
            brain_pane="p4",
            build_pane="p5",
            pi_run_id=None,
            stage="implement",
            status="RUN",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=now - 600.0,
            updated_at=now - 60.0,
            completed_at=None,
        )

        done_lane_op = LaneRecord(**{**done_lane.__dict__, "lane_id": "archlinux:repo-done-op", "issue_id": "repo-done-op"})

        # 1. CEO decision alert opened while remote lane is already DONE must persist.
        dec_alert, _ = ledger.open_alert(
            "ansible-ppyu: Close gate for live db-prod stalwart_v1 execution",
            body="Decision: Option A/B/C",
            lane_id="ansible-ppyu",
            issue_id="ansible-ppyu",
            repo="ansible",
            source="ceo_notify",
            dedupe_key="ansible-ppyu-live-db-close-gate",
        )
        # 2. Pre-DONE operational alert (created before completed_at) should auto-resolve on DONE.
        old_op_alert, _ = ledger.open_alert(
            "Permission needed: repo-done-op",
            body="old prompt",
            lane_id="repo-done-op",
            source="permission_blocked",
        )
        with ledger._connect() as conn:
            conn.execute("UPDATE alerts SET created_at = ? WHERE alert_id = ?", (now - 1200.0, old_op_alert.alert_id))
        # 3. CEO decision alert on a RUN lane that was already RUN before alert creation must persist.
        run_alert, _ = ledger.open_alert(
            "repo-run1: Decision needed",
            body="Decision while running",
            lane_id="repo-run1",
            source="ceo_notify",
        )

        snap = RemoteHostSnapshot(machine="archlinux", state="online", ok=True, lanes=[done_lane, done_lane_op, run_lane])
        resolved_count = ctl._reconcile_remote_lane_alerts([snap])
        self.assertEqual(resolved_count, 1)
        open_ids = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertIn(dec_alert.alert_id, open_ids)
        self.assertIn(run_alert.alert_id, open_ids)
        self.assertNotIn(old_op_alert.alert_id, open_ids)

        # 4. Once RUN lane genuinely advances past alert creation (>5s), run_alert resolves;
        #    DONE lane's dec_alert still persists until CLEANED/CANCELLED.
        run_lane_progressed = LaneRecord(**{**run_lane.__dict__, "updated_at": float(run_alert.created_at) + 30.0})
        snap2 = RemoteHostSnapshot(machine="archlinux", state="online", ok=True, lanes=[done_lane, run_lane_progressed])
        self.assertEqual(ctl._reconcile_remote_lane_alerts([snap2]), 1)
        open_ids2 = {a.alert_id for a in ledger.list_alerts(open_only=True)}
        self.assertEqual(open_ids2, {dec_alert.alert_id})

        # 5. Once DONE lane is CLEANED, dec_alert auto-resolves cleanly.
        cleaned_lane = LaneRecord(**{**done_lane.__dict__, "status": "CLEANED"})
        snap3 = RemoteHostSnapshot(machine="archlinux", state="online", ok=True, lanes=[cleaned_lane])
        self.assertEqual(ctl._reconcile_remote_lane_alerts([snap3]), 1)
        self.assertEqual(ledger.list_alerts(open_only=True), [])

    def test_done_stage_blocker_json_after_hq_approved_escalates_immediately(self) -> None:
        tmp = self.tmp_path / "done-blocker"
        tmp.mkdir()
        repo = tmp / "ansible"
        repo.mkdir()
        _init_git_repo(repo)
        wt = tmp / "wt-ppyu"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "factory/ansible-ppyu", str(wt), "HEAD"], check=True, capture_output=True)
        head_sha = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True).strip()

        ledger = FactoryLedger(tmp / "state.db")
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)
        lane = ledger.create_lane(
            lane_id="ansible-ppyu",
            issue_id="ansible-ppyu",
            repo_root=str(repo),
            repo_name="ansible",
            worktree_path=str(wt),
            branch="factory/ansible-ppyu",
            base_branch="main",
            base_sha=head_sha,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=3,
            builder_model="gemini-helium-high",
            workspace_id="ws-ppyu",
            orch_pane="p1",
            brain_pane="p2",
            build_pane="p3",
        )
        ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=time.time() - 10.0)
        fdir = wt / ".factory"
        fdir.mkdir(parents=True, exist_ok=True)
        write_json(fdir / "delivery.json", {"status": "delivered", "remote_verified": True, "merge_commit_sha": head_sha})
        write_json(fdir / "closeout.json", {"status": "done", "honcho": "saved", "wiki": "relayed"})
        write_json(fdir / "hq_approved.json", {"approved": True, "approved_by": "auto_done"})
        blocker_payload = {
            "failure": "Cannot close ansible-ppyu before live db-prod execution",
            "options": ["Option A: split bead", "Option B: keep open"],
            "recommended": "Option A",
            "needs_human": False,
        }
        write_json(fdir / "blocker.json", blocker_payload)
        hq_mtime = (fdir / "hq_approved.json").stat().st_mtime
        os.utime(fdir / "blocker.json", (hq_mtime + 2.0, hq_mtime + 2.0))

        wakes: list[tuple[str, dict]] = []
        with mock.patch.object(ctl, "_is_bead_closed", return_value=False), \
             mock.patch.object(ctl, "_wake_ceo", side_effect=lambda l, k, p, **_kw: wakes.append((k, p))):
            res = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id), agent_statuses={"p1": "idle", "p2": "idle", "p3": "idle"})
        self.assertEqual(len(wakes), 1)
        wake_key, packet = wakes[0]
        self.assertTrue(wake_key.startswith("done_blocker:"))
        self.assertEqual(packet["event"], "BLOCKED")
        self.assertEqual(packet["reason"], "bead_not_closed_blocker")
        self.assertEqual(packet["blocker"]["recommended"], "Option A")
        self.assertTrue((res.blocker_summary or "").startswith("done_blocker:"))

    def test_blocker_card_compaction_formatting_and_truncation_safety(self) -> None:
        from lib.controller import (
            extract_blocker_card_fields,
            format_blocker_decision_card,
            parse_blocker_card_fields,
            read_lane_blocker_context,
        )

        self.assertEqual(FactoryController._compact_blocker_inline(None), {})
        full_sha = "a1b2c3d4e5f6" + "0" * 28
        raw_blk = {
            "stage": "deliver",
            "goal": "Ship PR cleanly",
            "decision": "Approve force-with-lease?",
            "summary": "PR CI blocked on missing secret",
            "reason": "PR CI blocked on missing secret",
            "failure": "Job check failed",
            "error": "401 Unauthorized",
            "detail": "Token expired\\nline 2",
            "context": "Nightly rollout paused",
            "pr_url": "https://git.butakov.su/org/repo/pulls/42",
            "branch": "factory/sc-6vp",
            "sha": full_sha,
            "head_sha": full_sha,
            "commit_sha": full_sha,
            "source_sha": full_sha,
            "base_sha": "b" * 40,
            "suggested_action": "Rotate token and retry CI",
            "evidence": ["job 1 failed", "job 2 skipped", "log line 3", "log line 4", "log line 5", "log line 6", "log line 7"],
            "files_changed": [f"src/f{i}.py" for i in range(10)],
            "tests_run": [f"pytest test_{i}" for i in range(8)],
            "options": [f"Choice {i}" for i in range(1, 11)],
            "recommended": "Option 1",
            "risk": "Low - scoped to CI token",
            "needs_human": True,
        }
        compact = FactoryController._compact_blocker_inline(raw_blk)
        for key in (
            "stage",
            "goal",
            "decision",
            "summary",
            "reason",
            "failure",
            "error",
            "detail",
            "context",
            "pr_url",
            "branch",
            "sha",
            "head_sha",
            "commit_sha",
            "base_sha",
            "suggested_action",
            "evidence",
            "tests_run",
            "files_changed",
            "options",
            "recommended",
            "risk",
            "needs_human",
        ):
            self.assertIn(key, compact)
        self.assertEqual(compact["files_changed_count"], 10)
        self.assertEqual(len(compact["files_changed"]), 8)
        self.assertEqual(compact["tests_run_count"], 8)
        self.assertEqual(len(compact["tests_run"]), 6)
        self.assertEqual(len(compact["options"]), 9)
        self.assertEqual(len(compact["evidence"]), 6)
        self.assertNotIn("\\n", compact["detail"])
        self.assertTrue(compact["needs_human"])

        wt = self.tmp_path / "wt-card"
        fdir = wt / ".factory"
        fdir.mkdir(parents=True, exist_ok=True)
        write_json(
            fdir / "blocker.json",
            {
                "goal": "Unblock release PR",
                "summary": "Missing secret on worker",
                "reason": "Missing secret on worker",
                "evidence": "X" * 2500,
                "suggested_action": "Grant token",
                "options": ["Approve rotation", "Hold PR"],
                "recommended": "Option 1",
                "risk": "Low",
            },
        )
        write_json(
            fdir / "delivery.json",
            {
                "status": "pr_open",
                "pr_url": "https://git.butakov.su/org/repo/pulls/99",
                "branch": "factory/sc-6vp",
                "source_sha": full_sha,
            },
        )
        (fdir / "blocker.md").write_text("EXTRA " * 500, encoding="utf-8")

        card = read_lane_blocker_context(wt, fallback_summary="blocked", branch="factory/fallback", base_sha="c" * 40)
        self.assertNotIn("\\n", card)
        self.assertEqual(card.count("Missing secret on worker"), 1)
        self.assertIn("PR: https://git.butakov.su/org/repo/pulls/99", card)
        self.assertIn("Branch: factory/sc-6vp", card)
        self.assertIn(f"SHA: {full_sha[:12]}", card)
        self.assertIn("Suggested action: Grant token", card)
        self.assertIn("Options:\n1) Approve rotation\n2) Hold PR", card)
        self.assertIn("Recommended: Option 1", card)
        self.assertIn("Risk: Low", card)

        parsed = parse_blocker_card_fields(card)
        self.assertEqual(parsed["goal"], "Unblock release PR")
        self.assertEqual(parsed["pr_url"], "https://git.butakov.su/org/repo/pulls/99")
        self.assertEqual(parsed["branch"], "factory/sc-6vp")
        self.assertEqual(parsed["sha"], full_sha[:12])
        self.assertEqual(parsed["suggested_action"], "Grant token")
        self.assertEqual(parsed["risk"], "Low")

        list_card = format_blocker_decision_card(
            extract_blocker_card_fields(
                {
                    "summary": "Check failed",
                    "evidence": ["ci job timeout", "stderr line 2"],
                    "options": ["Retry", "Close"],
                }
            )
        )
        self.assertIn("Evidence:\n  - ci job timeout\n  - stderr line 2", list_card)
        self.assertEqual(parse_decision_options(list_card), [("1", "Retry"), ("2", "Close")])
        self.assertEqual(parse_blocker_card_fields(list_card)["evidence"], ["ci job timeout", "stderr line 2"])

        dict_card = format_blocker_decision_card(
            extract_blocker_card_fields({"evidence": {"job": "build", "exit_code": "137"}})
        )
        self.assertIn("Evidence:\n  job: build\n  exit_code: 137", dict_card)
        self.assertEqual(parse_blocker_card_fields(dict_card)["evidence"], {"job": "build", "exit_code": "137"})

    def test_wake_ceo_and_stale_needs_ceo_emit_structured_blocker_cards(self) -> None:
        repo = self.tmp_path / "demo-blk-card"
        wt_dir = self.tmp_path / "wt-blk-card"
        _init_git_repo(repo)
        ledger = FactoryLedger(db_path=self.tmp_path / "blk-card.db")
        herdr = HerdrClient(dry_run=False)
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            fleet_config=FleetConfig(role="master"),
            dry_run=False,
        )

        with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
            local_lane = ctl.spawn(repo, "sc-1", title="Local blocker", worktree_base_dir=wt_dir, use_herdr_worktree=False)
        local_fdir = Path(local_lane.worktree_path) / ".factory"
        local_fdir.mkdir(parents=True, exist_ok=True)
        write_json(
            local_fdir / "delivery.json",
            {
                "status": "pr_open",
                "pr_url": "https://git.butakov.su/org/repo/pulls/7",
                "source_sha": "d" * 40,
            },
        )
        write_json(
            local_fdir / "blocker.json",
            {
                "goal": "Merge PR #7",
                "failure": "Needs human approval",
                "suggested_action": "Approve PR #7",
                "evidence": ["Check passed", "Needs sign-off"],
                "options": ["Approve", "Hold"],
                "recommended": "Option 1",
                "risk": "Low",
                "needs_human": True,
            },
        )
        pkt_local = {
            "event": "BLOCKED",
            "lane_id": local_lane.lane_id,
            "stage": "deliver",
            "failure": "Needs human approval",
            "blocker": FactoryController._compact_blocker_inline(json.loads((local_fdir / "blocker.json").read_text())),
            "needs_human": True,
        }
        with mock.patch.object(herdr, "agent_prompt"), mock.patch.object(herdr, "notification_show"):
            ctl._wake_ceo(local_lane, "block:deliver:sc-1", pkt_local, notify_user=True)
        local_alerts = ledger.list_alerts(open_only=True, lane_id=local_lane.lane_id)
        self.assertEqual(len(local_alerts), 1)
        al_local = local_alerts[0]
        self.assertEqual(al_local.issue_id, "sc-1")
        self.assertEqual(al_local.repo, local_lane.repo_name)
        self.assertEqual(al_local.repo_path, local_lane.repo_root)
        self.assertIn("PR: https://git.butakov.su/org/repo/pulls/7", al_local.body)
        self.assertIn("Goal: Merge PR #7", al_local.body)
        self.assertIn("Recommended: Option 1", al_local.body)
        self.assertIn("Risk: Low", al_local.body)

        # Existing ceo_notify alert must not be overwritten.
        ledger.open_alert("Rich CEO", body="Existing rich alert", lane_id=local_lane.lane_id, source="ceo_notify")
        with mock.patch.object(herdr, "agent_prompt"), mock.patch.object(herdr, "notification_show"):
            ctl._wake_ceo(local_lane, "block:deliver:sc-1-b", pkt_local, notify_user=True)
        self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=local_lane.lane_id)), 1)

        from dataclasses import replace as dc_replace

        # Remote worker lane: relies solely on packet["blocker"] + top-level packet fields.
        remote_lane_db = ledger.create_lane(
            lane_id="stream-controller-sc-6vp",
            issue_id="sc-6vp",
            repo_root="/remote/stream-controller",
            repo_name="stream-controller",
            worktree_path="/remote/wt/sc-6vp",
            branch="factory/sc-6vp",
            base_branch="main",
            base_sha="e" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        remote_lane = dc_replace(remote_lane_db, machine="archlinux")
        remote_pkt = {
            "event": "BLOCKED",
            "lane_id": remote_lane.lane_id,
            "stage": "deliver",
            "branch": "factory/sc-6vp",
            "sha": "f" * 40,
            "pr_url": "https://git.butakov.su/org/sc/pulls/12",
            "blocker": {
                "goal": "Rollout v2",
                "summary": "Canary stalled",
                "suggested_action": "Rollback or override",
                "evidence": {"pod": "CrashLoopBackOff"},
                "options": ["Rollback", "Wait"],
                "recommended": "Option 1",
                "risk": "Medium",
            },
            "needs_human": True,
        }
        with mock.patch.object(herdr, "agent_prompt"), mock.patch.object(herdr, "notification_show"):
            ctl._wake_ceo(remote_lane, "block:deliver:sc-6vp", remote_pkt, notify_user=True)
        rem_alerts = ledger.list_alerts(open_only=True, lane_id=remote_lane.lane_id)
        self.assertEqual(len(rem_alerts), 1)
        al_rem = rem_alerts[0]
        self.assertEqual(al_rem.machine, "archlinux")
        self.assertEqual(al_rem.issue_id, "sc-6vp")
        self.assertEqual(al_rem.repo, "stream-controller")
        self.assertIn("PR: https://git.butakov.su/org/sc/pulls/12", al_rem.body)
        self.assertIn("Goal: Rollout v2", al_rem.body)
        self.assertIn("Suggested action: Rollback or override", al_rem.body)
        self.assertIn("pod: CrashLoopBackOff", al_rem.body)
        self.assertIn("Recommended: Option 1", al_rem.body)
        self.assertIn("Risk: Medium", al_rem.body)

        # _maybe_retry_stale_needs_ceo enriches remote lane from latest ceo_wake event packet.
        ledger.resolve_alerts(alert_id=al_rem.alert_id)
        remote_lane = dc_replace(
            ledger.update_lane(
                remote_lane.lane_id,
                status="NEEDS_CEO",
                last_ceo_wake_key="block:deliver:sc-6vp",
                last_ceo_wake_at=time.time() - 600.0,
                ceo_wake_retries=2,
                ceo_wake_pending=0,
            ),
            machine="archlinux",
        )
        with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "2"}):
            with mock.patch.object(herdr, "notification_show"):
                ctl._maybe_retry_stale_needs_ceo(remote_lane, ceo_status="done")
        esc_alerts = ledger.list_alerts(open_only=True, lane_id=remote_lane.lane_id)
        self.assertEqual(len(esc_alerts), 1)
        self.assertEqual(esc_alerts[0].machine, "archlinux")
        self.assertIn("NEEDS_CEO unhandled", esc_alerts[0].body)
        self.assertIn("PR: https://git.butakov.su/org/sc/pulls/12", esc_alerts[0].body)
        self.assertIn("Risk: Medium", esc_alerts[0].body)

    def test_build_pending_decisions_upgrades_short_blocker_and_decide_cli_prints_meta(self) -> None:
        import contextlib
        import io
        from lib.hq_snapshot import build_pending_decisions

        ledger = FactoryLedger(db_path=self.tmp_path / "dec-meta.db")
        wt = self.tmp_path / "wt-short"
        fdir = wt / ".factory"
        fdir.mkdir(parents=True, exist_ok=True)
        write_json(
            fdir / "delivery.json",
            {"status": "pr_open", "pr_url": "https://git.butakov.su/org/repo/pulls/55", "source_sha": "1" * 40},
        )
        write_json(
            fdir / "blocker.json",
            {
                "goal": "Ship feature",
                "summary": "Awaiting manual check",
                "evidence": ["Smoke test pending"],
                "suggested_action": "Verify staging",
                "options": ["Proceed", "Abort"],
                "recommended": "Option 1",
                "risk": "Low",
            },
        )
        lane = ledger.create_lane(
            lane_id="demo-short",
            issue_id="d-55",
            repo_root="/r/demo",
            repo_name="demo",
            worktree_path=str(wt),
            branch="factory/d-55",
            base_branch="main",
            base_sha="2" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="m",
        )
        ledger.open_alert(
            "NEEDS_CEO unhandled: demo-short",
            body="Lane demo-short (deliver) stayed in NEEDS_CEO unhandled for 12m after 2 CEO wake retries.",
            lane_id=lane.lane_id,
            source="blocker",
        )
        from dataclasses import replace as dc_replace

        rem_lane = dc_replace(
            ledger.create_lane(
                lane_id="rem-1",
                issue_id="r-1",
                repo_root="/r/rem",
                repo_name="rem",
                worktree_path="/remote/wt/rem-1",
                branch="factory/r-1",
                base_branch="main",
                base_sha="3" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="m",
            ),
            machine="archlinux",
        )
        ledger.open_alert(
            "Factory decision needed: rem-1",
            body="Goal: Remote ship\nPR: https://git.butakov.su/org/rem/pulls/9\nBranch: factory/r-1\nSHA: 333333333333\nEvidence: CI green\nSuggested action: Merge PR\nOptions:\n1) Merge\n2) Hold\nRecommended: Option 1\nRisk: Low",
            lane_id=rem_lane.lane_id,
            source="blocker",
            machine="archlinux",
        )

        decisions = build_pending_decisions(alerts=ledger.list_alerts(open_only=True), lanes=[lane, rem_lane])
        by_lane = {d["lane_id"]: d for d in decisions}
        short_item = by_lane["demo-short"]
        self.assertIn("NEEDS_CEO unhandled for 12m", short_item["body"])
        self.assertIn("PR: https://git.butakov.su/org/repo/pulls/55", short_item["body"])
        self.assertEqual(short_item["pr_url"], "https://git.butakov.su/org/repo/pulls/55")
        self.assertEqual(short_item["goal"], "Ship feature")
        self.assertEqual(short_item["risk"], "Low")
        self.assertEqual(short_item["suggested_action"], "Verify staging")
        self.assertIn("Smoke test pending", short_item["evidence"])
        self.assertEqual([o["key"] for o in short_item["options"]], ["1", "2"])

        rem_item = by_lane["rem-1"]
        self.assertEqual(rem_item["pr_url"], "https://git.butakov.su/org/rem/pulls/9")
        self.assertEqual(rem_item["goal"], "Remote ship")
        self.assertEqual(rem_item["risk"], "Low")
        self.assertEqual(rem_item["suggested_action"], "Merge PR")
        self.assertEqual(rem_item["evidence"], "CI green")

        cli = _load_cli_module()
        buf_dup = io.StringIO()
        with contextlib.redirect_stdout(buf_dup):
            cli._print_decision_card(rem_item)
        out_dup = buf_dup.getvalue()
        self.assertEqual(out_dup.count("PR: https://git.butakov.su/org/rem/pulls/9"), 1)
        self.assertEqual(out_dup.count("Goal: Remote ship"), 1)

        buf_extra = io.StringIO()
        with contextlib.redirect_stdout(buf_extra):
            cli._print_decision_card(
                {
                    "alert_id": "al-x",
                    "title": "Minimal body",
                    "body": "Approve deployment?",
                    "goal": "Ship v3",
                    "pr_url": "https://git.butakov.su/org/rem/pulls/10",
                    "risk": "Low",
                    "suggested_action": "Merge",
                    "evidence": "All checks green",
                    "options": [],
                }
            )
        out_extra = buf_extra.getvalue()
        self.assertIn("Goal: Ship v3", out_extra)
        self.assertIn("PR: https://git.butakov.su/org/rem/pulls/10", out_extra)
        self.assertIn("Risk: Low", out_extra)
        self.assertIn("Suggested action: Merge", out_extra)
        self.assertIn("Evidence: All checks green", out_extra)

        args = cli.build_parser().parse_args(["decide", "--list", "--json"])
        buf_json = io.StringIO()
        with (
            mock.patch.object(cli, "FactoryLedger", return_value=ledger),
            mock.patch.object(cli.FactoryController, "list_pending_decisions", return_value=decisions),
            contextlib.redirect_stdout(buf_json),
        ):
            rc = cli.cmd_decide(args)
        self.assertEqual(rc, 0)
        payload = json.loads(buf_json.getvalue())
        json_short = next(d for d in payload["decisions"] if d["lane_id"] == "demo-short")
        self.assertEqual(json_short["pr_url"], "https://git.butakov.su/org/repo/pulls/55")
        self.assertEqual(json_short["risk"], "Low")


if __name__ == "__main__":
    unittest.main()
