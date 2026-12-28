"""Unit tests for the persistent, reboot-proof Factory scheduled pipeline spawner."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL_PATH = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
SYSTEMD_USER_DIR = DOTFILES_ROOT / "factory" / ".config" / "systemd" / "user"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib import fleet  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.schedules import (  # noqa: E402
    MAX_HISTORY_ENTRIES,
    ScheduleRuntimeState,
    ScheduledSpawn,
    SchedulesConfig,
    SchedulesState,
    add_schedule,
    build_schedules_list_payload,
    build_schedules_status_payload,
    build_spawn_argv,
    format_schedules_list_text,
    format_schedules_status_text,
    format_slot_key,
    init_schedules_config,
    latest_due_slot,
    load_schedules_config,
    load_schedules_state,
    next_fire_time,
    parse_cron,
    remove_schedule,
    render_schedule_template,
    resolve_spawn_mode,
    resolve_timezone,
    save_schedules_config,
    save_schedules_state,
    set_schedule_enabled,
    tick_schedules,
)


def _utc_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


def _load_factory_ctl_module():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_schedules_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestCronParsingAndEvaluation(unittest.TestCase):
    def test_parse_valid_cron_expressions(self) -> None:
        spec = parse_cron("*/15 6-18/2 1,15 * 0,7")
        self.assertEqual(spec.minutes, frozenset({0, 15, 30, 45}))
        self.assertEqual(spec.hours, frozenset({6, 8, 10, 12, 14, 16, 18}))
        self.assertEqual(spec.days_of_month, frozenset({1, 15}))
        self.assertEqual(spec.months, frozenset(range(1, 13)))
        self.assertEqual(spec.days_of_week, frozenset({0}))
        self.assertFalse(spec.dom_star)
        self.assertFalse(spec.dow_star)

        # dow 5-7 covers Fri(5), Sat(6), Sun(0)
        weekend = parse_cron("30 6 * * 5-7")
        self.assertEqual(weekend.days_of_week, frozenset({5, 6, 0}))
        self.assertTrue(weekend.dom_star)
        self.assertFalse(weekend.dow_star)

        # dow */2 covers 0, 2, 4, 6
        every_other_day = parse_cron("0 0 * * */2")
        self.assertEqual(every_other_day.days_of_week, frozenset({0, 2, 4, 6}))

    def test_parse_invalid_cron_rejected(self) -> None:
        bad_exprs = [
            "",
            "* * * *",
            "* * * * * *",
            "60 * * * *",
            "* 24 * * *",
            "* * 0 * *",
            "* * 32 * *",
            "* * * 0 *",
            "* * * 13 *",
            "* * * * 8",
            "*/0 * * * *",
            "5-2 * * * *",
            "5/10 * * * *",
            "1,,2 * * * *",
            "foo * * * *",
            "0 0 31 2 *",
            "0 0 31 4,6,9,11 *",
        ]
        for expr in bad_exprs:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    parse_cron(expr)

    def test_dom_and_dow_vixie_or_semantics(self) -> None:
        # 2026-12-28 is a Monday (dow=1); 2026-12-15 is a Tuesday (dom=15)
        spec = parse_cron("0 9 15 * 1")
        self.assertTrue(spec.matches(datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)))
        self.assertTrue(spec.matches(datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)))
        self.assertFalse(spec.matches(datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)))

    def test_latest_due_slot_never_fires_before_created_at(self) -> None:
        # Monday 2026-12-28 06:30 UTC
        cron = "30 6 * * 1"
        # Created AFTER today's slot -> must NOT fire retroactively
        created_after = _utc_ts(2026, 12, 28, 7, 0, 0)
        now_later = _utc_ts(2026, 12, 28, 7, 15, 0)
        self.assertIsNone(latest_due_slot(cron, "UTC", now_ts=now_later, after_ts=created_after))

        # Created AT exact slot timestamp -> must NOT fire retroactively (strict > after_ts)
        exact_slot = _utc_ts(2026, 12, 28, 6, 30, 0)
        self.assertIsNone(latest_due_slot(cron, "UTC", now_ts=exact_slot, after_ts=exact_slot))

        # Created 1 second BEFORE slot -> MUST fire at exact slot
        before_slot = _utc_ts(2026, 12, 28, 6, 29, 59)
        due = latest_due_slot(cron, "UTC", now_ts=exact_slot, after_ts=before_slot)
        self.assertIsNotNone(due)
        assert due is not None
        self.assertEqual(format_slot_key(due), "2026-12-28T06:30Z")

    def test_latest_due_slot_reboot_catchup_and_lookback_cap(self) -> None:
        # Monday 2026-12-28 06:30 UTC
        cron = "30 6 * * 1"
        created = _utc_ts(2026, 12, 27, 20, 0, 0)

        # Host wakes up 5 hours after missed slot -> caught up once
        now_5h = _utc_ts(2026, 12, 28, 11, 30, 0)
        due = latest_due_slot(cron, "UTC", now_ts=now_5h, after_ts=created, max_lookback_hours=48)
        self.assertIsNotNone(due)
        assert due is not None
        self.assertEqual(format_slot_key(due), "2026-12-28T06:30Z")

        # Host wakes up 60 hours later (outside 48h lookback) -> ancient slot NOT fired
        now_60h = _utc_ts(2026, 12, 30, 18, 30, 0)
        self.assertIsNone(latest_due_slot(cron, "UTC", now_ts=now_60h, after_ts=created, max_lookback_hours=48))

    def test_next_fire_time_and_iana_timezone_fallback(self) -> None:
        # Monday 2026-12-28 06:30 UTC
        now = _utc_ts(2026, 12, 28, 6, 30, 0)
        nxt = next_fire_time("30 6 * * 1", "UTC", now_ts=now)
        self.assertIsNotNone(nxt)
        assert nxt is not None
        self.assertEqual(format_slot_key(nxt), "2027-01-04T06:30Z")

        # Leap year Feb 29
        leap = next_fire_time("0 12 29 2 *", "UTC", now_ts=_utc_ts(2026, 12, 21, 0, 0, 0))
        self.assertIsNotNone(leap)
        assert leap is not None
        self.assertEqual(format_slot_key(leap), "2028-02-29T12:00Z")

        # Invalid IANA timezone falls back safely to UTC
        tz_obj, resolved_name = resolve_timezone("Mars/Olympus_Mons")
        self.assertIs(tz_obj, timezone.utc)
        self.assertEqual(resolved_name, "UTC")

        # Valid IANA timezone (America/New_York is UTC-5 in December)
        ny_tz, ny_name = resolve_timezone("America/New_York")
        if ny_name == "America/New_York":
            nxt_ny = next_fire_time("0 9 * * *", "America/New_York", now_ts=_utc_ts(2026, 12, 28, 13, 0, 0))
            self.assertIsNotNone(nxt_ny)
            assert nxt_ny is not None
            self.assertEqual(format_slot_key(nxt_ny), "2026-12-28T14:00Z")

    def test_render_schedule_template_and_spawn_argv(self) -> None:
        slot = datetime(2026, 12, 28, 6, 30, tzinfo=timezone.utc)
        rendered = render_schedule_template("Weekly audit {iso_week} ({date}) {keep_literal}", slot)
        self.assertEqual(rendered, "Weekly audit 2026-W53 (2026-12-28) {keep_literal}")

        self.assertEqual(resolve_spawn_mode("local-only"), "local-only")
        self.assertEqual(resolve_spawn_mode("squash"), "deliver")
        self.assertEqual(resolve_spawn_mode("branch"), "pr")
        self.assertEqual(resolve_spawn_mode("pr"), "pr")

        sched = ScheduledSpawn(
            id="weekly-audit",
            cron="30 6 * * 1",
            repo="~/dotfiles",
            title="Weekly audit {iso_week}",
            body="Run audit on {date}",
            note="Keep changes small",
            mode="squash",
            lanes=3,
            priority=1,
            labels=["auto-factory", "scheduled"],
            target_machine="asus-nix",
        )
        argv = build_spawn_argv(
            sched,
            rendered_title="Weekly audit 2026-W53",
            rendered_body="Run audit on 2026-12-28",
            rendered_note="Keep changes small",
            expanded_repo="/home/linroot/dotfiles",
            factory_ctl_bin="/home/linroot/.local/bin/factory-ctl",
        )
        self.assertEqual(
            argv,
            [
                "/home/linroot/.local/bin/factory-ctl",
                "--on",
                "asus-nix",
                "spawn",
                "--new",
                "Weekly audit 2026-W53",
                "--repo",
                "/home/linroot/dotfiles",
                "--mode",
                "deliver",
                "--lanes",
                "3",
                "--priority",
                "1",
                "--no-focus",
                "--body",
                "Run audit on 2026-12-28",
                "--note",
                "Keep changes small",
                "--label",
                "auto-factory",
                "--label",
                "scheduled",
            ],
        )


class TestConfigStateAndTickExecution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-sched-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.cfg_path = self.tmp_path / "schedules.json"
        self.state_path = self.tmp_path / "schedules-state.json"
        self.fleet_path = self.tmp_path / "fleet.json"
        self.db_path = self.tmp_path / "factory.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def _write_fleet(self, role: str) -> None:
        self.fleet_path.write_text(json.dumps({"role": role, "host_name": "test-host"}), encoding="utf-8")

    def test_init_does_not_overwrite_and_crud_validates(self) -> None:
        path, created, cfg = init_schedules_config(config_path=self.cfg_path)
        self.assertEqual(path, self.cfg_path)
        self.assertTrue(created)
        self.assertEqual(cfg.schema_version, 1)

        entry = ScheduledSpawn(
            id="daily-check",
            cron="0 8 * * *",
            repo="~/dotfiles",
            title="Daily check {date}",
            created_at=_utc_ts(2026, 12, 28, 7, 0, 0),
        )
        add_schedule(entry, config_path=self.cfg_path)

        # Re-init must NOT overwrite existing schedule
        _, created2, cfg2 = init_schedules_config(config_path=self.cfg_path)
        self.assertFalse(created2)
        self.assertEqual(len(cfg2.schedules), 1)

        # Duplicate add fails without replace_existing
        with self.assertRaises(ValueError):
            add_schedule(entry, config_path=self.cfg_path, replace_existing=False)

        # Invalid slug rejected
        with self.assertRaises(ValueError):
            add_schedule(
                ScheduledSpawn(id="Bad Slug!", cron="0 8 * * *", repo="~/dotfiles", title="x"),
                config_path=self.cfg_path,
            )

        # Replace works
        updated = ScheduledSpawn(
            id="daily-check",
            cron="30 8 * * *",
            repo="~/dotfiles",
            title="Updated {date}",
            created_at=_utc_ts(2026, 12, 28, 7, 0, 0),
        )
        add_schedule(updated, config_path=self.cfg_path, replace_existing=True)
        loaded = load_schedules_config(config_path=self.cfg_path)
        self.assertEqual(loaded.schedules[0].cron, "30 8 * * *")

        # Enable / disable / remove
        set_schedule_enabled("daily-check", False, config_path=self.cfg_path)
        self.assertFalse(load_schedules_config(config_path=self.cfg_path).schedules[0].enabled)
        set_schedule_enabled("daily-check", True, config_path=self.cfg_path)
        self.assertTrue(load_schedules_config(config_path=self.cfg_path).schedules[0].enabled)

        remove_schedule("daily-check", config_path=self.cfg_path, state_path=self.state_path)
        self.assertEqual(load_schedules_config(config_path=self.cfg_path).schedules, [])

    def test_tick_if_master_gate(self) -> None:
        self._write_fleet("worker")
        res_worker = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            fleet_config_path=self.fleet_path,
            ledger=self.ledger,
            if_master=True,
            env={},
        )
        self.assertEqual(res_worker["ok"], True)
        self.assertEqual(res_worker["skipped"], "not_master")
        self.assertEqual(res_worker["role"], "worker")

        self._write_fleet("standalone")
        res_standalone = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            fleet_config_path=self.fleet_path,
            ledger=self.ledger,
            if_master=True,
            env={},
        )
        self.assertEqual(res_standalone["skipped"], "not_master")

    def test_tick_spawns_once_keeps_config_clean_and_tags_lane_meta(self) -> None:
        self._write_fleet("master")
        created_at = _utc_ts(2026, 12, 27, 20, 0, 0)
        add_schedule(
            ScheduledSpawn(
                id="monday-sync",
                cron="30 6 * * 1",
                repo="~/dotfiles",
                title="Monday sync {iso_week} {date}",
                mode="local-only",
                lanes=2,
                priority=2,
                labels=["scheduled"],
                created_at=created_at,
            ),
            config_path=self.cfg_path,
        )
        config_bytes_before = self.cfg_path.read_bytes()

        # Pre-create lane inside fake spawn_fn to verify pipeline_meta tagging
        calls: list[tuple[list[str], dict]] = []

        def fake_spawn(sched: ScheduledSpawn, argv: list[str], ctx: dict) -> dict:
            calls.append((argv, ctx))
            self.ledger.create_lane(
                lane_id="dotfiles-s1",
                issue_id="dotfiles-s1",
                repo_root="/home/linroot/dotfiles",
                repo_name="dotfiles",
                worktree_path="/tmp/wt-s1",
                branch="task/s1",
                base_branch="main",
                base_sha="deadbeef",
                delivery_mode="local-only",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-4-hydrogen-low",
                workspace_id="sp1",
                orch_pane="p1",
                brain_pane="p1",
                build_pane="p2",
                pi_run_id=None,
            )
            return {"ok": True, "lane_id": "dotfiles-s1", "issue_id": "dotfiles-s1"}

        # Dry-run first: does NOT invoke spawn_fn or write state
        now_mon = _utc_ts(2026, 12, 28, 6, 45, 0)
        dry = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            fleet_config_path=self.fleet_path,
            ledger=self.ledger,
            if_master=True,
            dry_run=True,
            now_ts=now_mon,
            spawn_fn=fake_spawn,
            env={},
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(len(dry["due"]), 1)
        self.assertEqual(dry["due"][0]["title"], "Monday sync 2026-W53 2026-12-28")
        self.assertEqual(len(calls), 0)
        self.assertFalse(self.state_path.exists())

        # Live tick: spawns once, writes state file, leaves schedules.json untouched!
        res = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            fleet_config_path=self.fleet_path,
            ledger=self.ledger,
            if_master=True,
            now_ts=now_mon,
            spawn_fn=fake_spawn,
            env={},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["spawned"]), 1)
        self.assertEqual(res["spawned"][0]["slot"], "2026-12-28T06:30Z")
        self.assertEqual(res["spawned"][0]["lane_id"], "dotfiles-s1")
        self.assertEqual(self.cfg_path.read_bytes(), config_bytes_before)
        self.assertTrue(self.state_path.is_file())

        # Lane metadata tagged with schedule_id and schedule_slot
        lane = self.ledger.get_lane("dotfiles-s1")
        assert lane is not None
        self.assertEqual(lane.pipeline_meta.get("schedule_id"), "monday-sync")
        self.assertEqual(lane.pipeline_meta.get("schedule_slot"), "2026-12-28T06:30Z")

        # Second tick 15 min later does NOT double-fire
        res2 = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            fleet_config_path=self.fleet_path,
            ledger=self.ledger,
            if_master=True,
            now_ts=_utc_ts(2026, 12, 28, 7, 0, 0),
            spawn_fn=fake_spawn,
            env={},
        )
        self.assertEqual(res2["spawned"], [])
        self.assertEqual(len(calls), 1)

    def test_skip_if_active_prevents_overlap_and_recovers_after_done(self) -> None:
        created_at = _utc_ts(2026, 12, 27, 0, 0, 0)
        add_schedule(
            ScheduledSpawn(
                id="hourly-job",
                cron="0 * * * *",
                repo="~/dotfiles",
                title="Hourly {date}",
                skip_if_active=True,
                created_at=created_at,
            ),
            config_path=self.cfg_path,
        )
        # Existing active lane tagged with schedule_id
        self.ledger.create_lane(
            lane_id="dotfiles-active",
            issue_id="dotfiles-active",
            repo_root="/home/linroot/dotfiles",
            repo_name="dotfiles",
            worktree_path="/tmp/wt-act",
            branch="task/act",
            base_branch="main",
            base_sha="deadbeef",
            delivery_mode="local-only",
            delivery_style="local_squash_no_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-low",
            workspace_id="sp1",
            orch_pane="p1",
            brain_pane="p1",
            build_pane="p2",
            pi_run_id=None,
            pipeline_meta={"schedule_id": "hourly-job"},
        )
        spawn_calls = 0

        def fake_spawn(_s, _a, _c):
            nonlocal spawn_calls
            spawn_calls += 1
            return {"ok": True, "lane_id": f"dotfiles-run-{spawn_calls}", "issue_id": f"dotfiles-run-{spawn_calls}"}

        t1 = _utc_ts(2026, 12, 28, 10, 5, 0)
        res_skip = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            ledger=self.ledger,
            now_ts=t1,
            spawn_fn=fake_spawn,
            env={},
        )
        self.assertEqual(res_skip["spawned"], [])
        self.assertEqual(len(res_skip["skipped_active"]), 1)
        self.assertEqual(res_skip["skipped_active"][0]["active_lane_id"], "dotfiles-active")
        self.assertEqual(spawn_calls, 0)

        # Must NOT have advanced last_fired_slot / last_fired_at
        st = load_schedules_state(state_path=self.state_path).schedules["hourly-job"]
        self.assertEqual(st.last_status, "skipped_active")
        self.assertEqual(st.last_fired_slot, "")
        self.assertIsNone(st.last_fired_at)

        # Once active lane completes, next tick fires cleanly
        self.ledger.update_lane("dotfiles-active", status="DONE")
        res_go = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            ledger=self.ledger,
            now_ts=_utc_ts(2026, 12, 28, 10, 20, 0),
            spawn_fn=fake_spawn,
            env={},
        )
        self.assertEqual(len(res_go["spawned"]), 1)
        self.assertEqual(spawn_calls, 1)

    def test_force_and_error_isolation_and_history_cap(self) -> None:
        add_schedule(
            ScheduledSpawn(
                id="broken-sched",
                cron="0 6 * * *",
                repo="~/dotfiles",
                title="Broken",
                created_at=_utc_ts(2026, 12, 27, 0, 0, 0),
            ),
            config_path=self.cfg_path,
        )
        add_schedule(
            ScheduledSpawn(
                id="healthy-sched",
                cron="0 6 * * *",
                repo="~/dotfiles",
                title="Healthy",
                enabled=False,
                created_at=_utc_ts(2026, 12, 27, 0, 0, 0),
            ),
            config_path=self.cfg_path,
        )

        def flaky_spawn(sched: ScheduledSpawn, _argv, _ctx):
            if sched.id == "broken-sched":
                return {"ok": False, "error": "repo locked"}
            return {"ok": True, "lane_id": "dotfiles-ok", "issue_id": "dotfiles-ok"}

        # Broken schedule records error without advancing last_fired_slot
        res_err = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            ledger=self.ledger,
            now_ts=_utc_ts(2026, 12, 28, 6, 10, 0),
            spawn_fn=flaky_spawn,
            env={},
        )
        self.assertFalse(res_err["ok"])
        self.assertEqual(len(res_err["errors"]), 1)
        st_err = load_schedules_state(state_path=self.state_path).schedules["broken-sched"]
        self.assertEqual(st_err.last_status, "error")
        self.assertEqual(st_err.last_error, "repo locked")
        self.assertEqual(st_err.last_fired_slot, "")

        # --force fires even a disabled schedule
        res_force = tick_schedules(
            config_path=self.cfg_path,
            state_path=self.state_path,
            ledger=self.ledger,
            force_id="healthy-sched",
            now_ts=_utc_ts(2026, 12, 28, 9, 12, 0),
            spawn_fn=flaky_spawn,
            env={},
        )
        self.assertTrue(res_force["ok"])
        self.assertEqual(len(res_force["spawned"]), 1)
        self.assertTrue(res_force["spawned"][0]["forced"])

        # History cap at 50 entries
        state = SchedulesState()
        st = state.get("cap-test")
        for i in range(MAX_HISTORY_ENTRIES + 25):
            st.append_history(ts=float(i), slot=f"slot-{i}", status="spawned")
        save_schedules_state(state, state_path=self.state_path)
        reloaded = load_schedules_state(state_path=self.state_path)
        self.assertEqual(len(reloaded.schedules["cap-test"].history), MAX_HISTORY_ENTRIES)
        self.assertEqual(reloaded.schedules["cap-test"].history[-1]["slot"], f"slot-{MAX_HISTORY_ENTRIES + 24}")


class TestSystemdUnitsAndCLI(unittest.TestCase):
    def test_systemd_unit_files_and_fleet_master_enable(self) -> None:
        timer_text = (SYSTEMD_USER_DIR / "factory-schedules.timer").read_text(encoding="utf-8")
        service_text = (SYSTEMD_USER_DIR / "factory-schedules.service").read_text(encoding="utf-8")

        self.assertIn("OnCalendar=*:0/15", timer_text)
        self.assertIn("RandomizedDelaySec=60", timer_text)
        self.assertIn("Persistent=true", timer_text)
        self.assertIn("WantedBy=timers.target", timer_text)

        self.assertIn("Type=oneshot", service_text)
        self.assertIn("WorkingDirectory=-%h/.local/state/factory", service_text)
        self.assertIn("ExecStart=%h/.local/bin/factory-ctl schedule tick --if-master --json", service_text)
        self.assertIn("TimeoutStartSec=3min", service_text)

        # Verify _ensure_factory_systemd_units enables factory-schedules.timer on master ONLY
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "factory"
            unit_dir = home / ".config" / "systemd" / "user"
            cfg_dir.mkdir(parents=True)
            unit_dir.mkdir(parents=True)
            (unit_dir / "factory-watch.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-schedules.timer").write_text(timer_text, encoding="utf-8")
            (unit_dir / "factory-worker-space.service").write_text("[Unit]\n", encoding="utf-8")

            def fake_run(argv, **_kwargs):
                if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-enabled"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="disabled\n", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
                if argv[:4] == ["systemctl", "--user", "enable", "--now"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[0] == "loginctl":
                    return subprocess.CompletedProcess(argv, 0, stdout="yes\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "master"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                master_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                master_res["services"],
                {
                    "factory-watch.service": "enabled_started",
                    "factory-schedules.timer": "enabled_started",
                },
            )

            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "worker"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                worker_res = fleet._ensure_factory_systemd_units(home)
            self.assertNotIn("factory-schedules.timer", worker_res["services"])
            self.assertIn("factory-worker-space.service", worker_res["services"])

    def test_factory_ctl_schedule_cli_roundtrip(self) -> None:
        mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory(prefix="factory-sched-cli-") as tmp:
            base = Path(tmp)
            cfg = base / "schedules.json"
            state = base / "schedules-state.json"
            fleet_cfg = base / "fleet.json"
            db = base / "factory.db"
            fleet_cfg.write_text(json.dumps({"role": "worker"}), encoding="utf-8")

            def run_cli(*argv: str) -> tuple[int, str]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = mod.main(list(argv))
                return rc, buf.getvalue()

            rc, out = run_cli("schedule", "init", "--config", str(cfg), "--state", str(state), "--json")
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["created"])

            rc, out = run_cli(
                "schedule",
                "add",
                "--id",
                "weekly-docs",
                "--cron",
                "30 6 * * 1",
                "--repo",
                "~/dotfiles",
                "--title",
                "Weekly docs {iso_week}",
                "--mode",
                "local-only",
                "--lanes",
                "2",
                "--priority",
                "2",
                "--label",
                "scheduled",
                "--config",
                str(cfg),
                "--json",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["schedule"]["id"], "weekly-docs")

            rc, out = run_cli("schedule", "list", "--config", str(cfg), "--state", str(state), "--json")
            self.assertEqual(rc, 0)
            ls_data = json.loads(out)
            self.assertEqual(len(ls_data["schedules"]), 1)
            self.assertTrue(ls_data["schedules"][0]["next_fire_utc"])
            self.assertIn("weekly-docs", format_schedules_list_text(ls_data))

            rc, out = run_cli(
                "schedule",
                "status",
                "--config",
                str(cfg),
                "--state",
                str(state),
                "--fleet-config",
                str(fleet_cfg),
                "--json",
            )
            self.assertEqual(rc, 0)
            st_data = json.loads(out)
            self.assertEqual(st_data["enabled_count"], 1)
            self.assertIsNotNone(st_data["next_fire"])
            self.assertIn("weekly-docs", format_schedules_status_text(st_data))

            rc, out = run_cli("schedule", "disable", "weekly-docs", "--config", str(cfg), "--json")
            self.assertEqual(rc, 0)
            self.assertFalse(json.loads(out)["enabled"])

            rc, out = run_cli("schedule", "enable", "weekly-docs", "--config", str(cfg), "--json")
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["enabled"])

            rc, out = run_cli(
                "--db",
                str(db),
                "schedule",
                "tick",
                "--if-master",
                "--config",
                str(cfg),
                "--state",
                str(state),
                "--fleet-config",
                str(fleet_cfg),
                "--json",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["skipped"], "not_master")

            rc, out = run_cli(
                "schedule",
                "remove",
                "weekly-docs",
                "--config",
                str(cfg),
                "--state",
                str(state),
                "--json",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["removed"], "weekly-docs")

    def test_legacy_flash_note_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "schedules.json"
            state_path = root / "schedules-state.json"
            legacy_note = "Weekly audit delegates collection (flash / flash_lite) and preserves report."
            unrelated_note = "Keep this custom note untouched."
            raw_payload = {
                "schema_version": 1,
                "enabled": True,
                "schedules": [
                    {
                        "id": "weekly-factory-audit",
                        "enabled": True,
                        "cron": "0 8 * * 1",
                        "tz": "UTC",
                        "repo": str(DOTFILES_ROOT),
                        "title": "Weekly audit {iso_week}",
                        "body": "Run audit",
                        "note": legacy_note,
                        "mode": "local-only",
                        "lanes": 2,
                        "priority": 2,
                        "labels": ["audit"],
                        "target_machine": "",
                        "skip_if_active": True,
                        "created_at": _utc_ts(2026, 12, 20),
                    },
                    {
                        "id": "other-job",
                        "enabled": True,
                        "cron": "0 9 * * 2",
                        "tz": "UTC",
                        "repo": str(DOTFILES_ROOT),
                        "title": "Other {iso_week}",
                        "body": "",
                        "note": unrelated_note,
                        "mode": "local-only",
                        "lanes": 2,
                        "priority": 2,
                        "labels": [],
                        "target_machine": "",
                        "skip_if_active": True,
                        "created_at": _utc_ts(2026, 12, 20),
                    },
                ],
            }
            cfg_path.write_text(json.dumps(raw_payload, indent=2) + "\n", encoding="utf-8")

            loaded = load_schedules_config(config_path=cfg_path)
            migrated_note = loaded.schedules[0].note
            self.assertIn("'Gemini Helium (Medium)' / 'Gemini Helium (Low)'", migrated_note)
            self.assertNotIn("flash", migrated_note.lower())
            self.assertNotIn("hydrogen", migrated_note.lower())
            self.assertEqual(loaded.schedules[1].note, unrelated_note)
            disk_after_load = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_load["schedules"][0]["note"], legacy_note)

            dry_res = tick_schedules(
                config_path=cfg_path,
                state_path=state_path,
                dry_run=True,
                now_ts=_utc_ts(2026, 12, 21, 7, 0),
                spawn_fn=lambda *_a: {"ok": True},
            )
            self.assertTrue(dry_res["ok"])
            disk_after_dry = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_dry["schedules"][0]["note"], legacy_note)

            tick_res = tick_schedules(
                config_path=cfg_path,
                state_path=state_path,
                dry_run=False,
                now_ts=_utc_ts(2026, 12, 21, 7, 0),
                spawn_fn=lambda *_a: {"ok": True},
            )
            self.assertTrue(tick_res["ok"])
            disk_after_tick = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_tick["schedules"][0]["note"], migrated_note)
            self.assertEqual(disk_after_tick["schedules"][1]["note"], unrelated_note)

            cfg_path.write_text(json.dumps(raw_payload, indent=2) + "\n", encoding="utf-8")
            path, created, init_cfg = init_schedules_config(config_path=cfg_path)
            self.assertEqual(path, cfg_path)
            self.assertFalse(created)
            self.assertEqual(init_cfg.schedules[0].note, migrated_note)
            disk_after_init = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_init["schedules"][0]["note"], migrated_note)
            self.assertEqual(disk_after_init["schedules"][1]["note"], unrelated_note)


if __name__ == "__main__":
    unittest.main()
