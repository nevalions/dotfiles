"""Offline unit tests for proactive fleet Beads auto-sync and missing-issue retry."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL_PATH = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib import controller  # noqa: E402
from lib.beads import BeadIssue, _issue_from_dict, get_fresh_bead_snapshot  # noqa: E402
from lib.capabilities import HostCapabilities  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import FleetConfig, RemoteHostSnapshot  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import AlertRecord, FactoryLedger, LaneRecord, ProactiveTriageRecord  # noqa: E402
from lib.proactive import (  # noqa: E402
    DEFAULT_BEADS_SYNC_INTERVAL_S,
    ProactiveCandidate,
    ProactiveConfig,
    ProactiveTickPlan,
    check_bead_dependencies,
    check_duplicate_kube_alert,
    check_manual_or_wrong_repo,
    detect_desktop_hardware_requirements,
    detect_manual_or_wrong_repo_markers,
    evaluate_proactive_tick,
    execute_proactive_plan,
    extract_open_blocking_dependencies,
    gather_proactive_candidates,
    load_proactive_config,
    merge_proactive_closed_issues,
    parse_kube_alert_identity,
    run_pre_spawn_admission_preflight,
    save_proactive_config,
)


def _load_factory_ctl_module():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_proactive_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestProactiveBeadsSyncConfig(unittest.TestCase):
    def test_defaults_env_override_clamp_and_cli_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cfg_path = td / "proactive.json"
            default_cfg = ProactiveConfig()
            self.assertEqual(default_cfg.beads_sync_interval_s, DEFAULT_BEADS_SYNC_INTERVAL_S)
            self.assertEqual(default_cfg.to_dict()["beads_sync_interval_s"], 900.0)

            save_proactive_config(ProactiveConfig(enabled=True, beads_sync_interval_s=300.0), config_path=cfg_path)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.beads_sync_interval_s, 300.0)

            env_over = load_proactive_config(
                config_path=cfg_path,
                env={"FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S": "45"},
            )
            self.assertEqual(env_over.beads_sync_interval_s, 45.0)

            env_zero = load_proactive_config(
                config_path=cfg_path,
                env={"FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S": "0"},
            )
            self.assertEqual(env_zero.beads_sync_interval_s, 0.0)

            env_neg = load_proactive_config(
                config_path=cfg_path,
                env={"FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S": "-12"},
            )
            self.assertEqual(env_neg.beads_sync_interval_s, 0.0)

            env_bad = load_proactive_config(
                config_path=cfg_path,
                env={"FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S": "not-a-number"},
            )
            self.assertEqual(env_bad.beads_sync_interval_s, DEFAULT_BEADS_SYNC_INTERVAL_S)

            ctl_mod = _load_factory_ctl_module()
            parser = ctl_mod.build_parser()

            buf1 = io.StringIO()
            args1 = parser.parse_args(["proactive", "init", "--config", str(cfg_path), "--beads-sync-interval", "120"])
            with contextlib.redirect_stdout(buf1):
                rc1 = ctl_mod.cmd_proactive(args1)
            self.assertEqual(rc1, 0)
            self.assertEqual(json.loads(buf1.getvalue())["config"]["beads_sync_interval_s"], 120.0)

            buf2 = io.StringIO()
            args2 = parser.parse_args(["proactive", "init", "--config", str(cfg_path), "--max-auto-lanes", "3"])
            with contextlib.redirect_stdout(buf2):
                rc2 = ctl_mod.cmd_proactive(args2)
            self.assertEqual(rc2, 0)
            saved2 = json.loads(buf2.getvalue())["config"]
            self.assertEqual(saved2["max_auto_lanes"], 3)
            self.assertEqual(saved2["beads_sync_interval_s"], 120.0)

            db_path = td / "state.db"
            ledger = FactoryLedger(db_path=db_path)
            ledger.record_event(
                "proactive_beads_sync",
                {"trigger": "periodic", "ok": True, "synced_repos": 2},
            )
            buf3 = io.StringIO()
            args3 = parser.parse_args(["--db", str(db_path), "proactive", "status", "--config", str(cfg_path)])
            fake_caps = HostCapabilities(
                host_name="bay-claw",
                capable=True,
                reasons=(),
                hc_reachable=True,
                tools={},
                free_ram_gb=16.0,
                free_disk_gb=100.0,
                cpu_count=8,
                forgejo_token_present=True,
                kube_contexts=(),
                kube_watch_ready={},
            )
            with (
                mock.patch.object(ctl_mod, "probe_host_capabilities", return_value=fake_caps),
                contextlib.redirect_stdout(buf3),
            ):
                rc3 = ctl_mod.cmd_proactive(args3)
            self.assertEqual(rc3, 0)
            status_payload = json.loads(buf3.getvalue())
            kinds = [ev["kind"] for ev in status_payload["recent_events"]]
            self.assertIn("proactive_beads_sync", kinds)


class TestProactiveTickPeriodicBeadsSync(unittest.TestCase):
    def _make_controller(
        self,
        td: Path,
        *,
        role: str = "master",
        beads_sync_interval_s: float = 600.0,
        dry_run: bool = False,
        db_name: str = "state.db",
    ) -> FactoryController:
        return FactoryController(
            ledger=FactoryLedger(db_path=td / db_name),
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(active_gates={}, calibration_log=td / f"{db_name}.jev.jsonl"),
            fleet_config=FleetConfig(role=role, host_name="bay-claw" if role == "master" else "local-box"),
            proactive_config=ProactiveConfig(
                enabled=True,
                mode="propose_and_labeled",
                beads_sync_interval_s=beads_sync_interval_s,
            ),
            dry_run=dry_run,
        )

    def test_tick_runs_sync_before_collect_throttles_persisted_and_resyncs_after_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            order: list[str] = []
            repo_path = td / "dotfiles"
            repo_path.mkdir()

            def fake_sync(_cfg: FleetConfig, **kwargs: object) -> dict[str, object]:
                order.append("sync")
                self.assertEqual(kwargs.get("local_repos"), [repo_path])
                return {
                    "summary": {
                        "ok": True,
                        "synced_repos": 1,
                        "skipped_no_remote": 0,
                        "skipped_no_remote_dolt_ref": 0,
                        "failed_repos": 0,
                    },
                    "offline_machines": ["asus-nix"],
                }

            def fake_collect_local(_repos: object) -> dict[str, object]:
                order.append("collect_local")
                return {"issues": [], "errors": {}}

            def fake_collect_fleet(*_args: object, **_kwargs: object) -> list[RemoteHostSnapshot]:
                order.append("collect_fleet")
                return [
                    RemoteHostSnapshot(
                        machine="archlinux",
                        state="connected",
                        ok=True,
                        role="worker",
                        beads_snapshot={"issues": []},
                    ),
                    RemoteHostSnapshot(
                        machine="asus-nix",
                        state="disconnected",
                        ok=False,
                        role="worker",
                        error="ssh timeout",
                    ),
                ]

            ctl1 = self._make_controller(td, beads_sync_interval_s=600.0)
            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[repo_path]),
                mock.patch.object(controller, "sync_fleet_beads", side_effect=fake_sync) as sync_mock,
                mock.patch.object(controller, "collect_local_beads", side_effect=fake_collect_local),
                mock.patch.object(controller, "collect_fleet_snapshots", side_effect=fake_collect_fleet),
            ):
                res1 = ctl1.tick_proactive(force=True)
                res2 = ctl1.tick_proactive(force=True)

            self.assertEqual(order, ["sync", "collect_local", "collect_fleet", "collect_local", "collect_fleet"])
            self.assertEqual(sync_mock.call_count, 1)
            self.assertTrue(res1["beads_sync"]["attempted"])
            self.assertEqual(res1["beads_sync"]["offline_machines"], ["asus-nix"])
            self.assertEqual(res1["online_workers"], ["archlinux"])
            self.assertFalse(res2["beads_sync"]["attempted"])
            self.assertEqual(res2["beads_sync"]["reason"], "throttled")

            state_path = td / "proactive-beads-sync.json"
            self.assertTrue(state_path.is_file())
            sync_events = [ev for ev in ctl1.ledger.list_events() if ev.kind == "proactive_beads_sync"]
            self.assertEqual(len(sync_events), 1)
            self.assertEqual(sync_events[0].payload["trigger"], "periodic")
            self.assertTrue(sync_events[0].payload["ok"])

            ctl2 = self._make_controller(td, beads_sync_interval_s=600.0)
            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[repo_path]),
                mock.patch.object(controller, "sync_fleet_beads", side_effect=fake_sync) as sync_mock2,
                mock.patch.object(controller, "collect_local_beads", side_effect=fake_collect_local),
                mock.patch.object(controller, "collect_fleet_snapshots", side_effect=fake_collect_fleet),
            ):
                res3 = ctl2.tick_proactive(force=True)
            sync_mock2.assert_not_called()
            self.assertEqual(res3["beads_sync"]["reason"], "throttled")

            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            state_data["last_sync_at"] = time.time() - 605.0
            state_path.write_text(json.dumps(state_data), encoding="utf-8")

            ctl3 = self._make_controller(td, beads_sync_interval_s=600.0)
            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[repo_path]),
                mock.patch.object(controller, "sync_fleet_beads", side_effect=fake_sync) as sync_mock3,
                mock.patch.object(controller, "collect_local_beads", side_effect=fake_collect_local),
                mock.patch.object(controller, "collect_fleet_snapshots", side_effect=fake_collect_fleet),
            ):
                res4 = ctl3.tick_proactive(force=True)
            sync_mock3.assert_called_once()
            self.assertTrue(res4["beads_sync"]["attempted"])

    def test_tick_skips_disabled_dry_run_standalone_and_busy_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ctl_disabled = self._make_controller(td, beads_sync_interval_s=0.0, db_name="dis.db")
            ctl_dry = self._make_controller(td, beads_sync_interval_s=600.0, dry_run=True, db_name="dry.db")
            ctl_sa = self._make_controller(td, role="standalone", beads_sync_interval_s=600.0, db_name="sa.db")
            ctl_busy = self._make_controller(td, beads_sync_interval_s=600.0, db_name="busy.db")

            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[]),
                mock.patch.object(controller, "collect_local_beads", return_value={"issues": [], "errors": {}}),
                mock.patch.object(controller, "collect_fleet_snapshots", return_value=[]),
                mock.patch.object(controller, "sync_fleet_beads") as sync_mock,
            ):
                self.assertEqual(ctl_disabled.tick_proactive(force=True)["beads_sync"]["reason"], "disabled")
                self.assertEqual(ctl_dry.tick_proactive(force=True)["beads_sync"]["reason"], "dry_run")
                self.assertEqual(ctl_sa.tick_proactive(force=True)["beads_sync"]["reason"], "not_master")

                lock_path = td / "proactive-beads-sync.lock"
                with open(lock_path, "a+") as fh:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        res_busy = ctl_busy.tick_proactive(force=True)
                    finally:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                self.assertEqual(res_busy["beads_sync"]["reason"], "busy")
            sync_mock.assert_not_called()

    def test_tick_fail_open_on_sync_exception_and_throttles_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ctl = self._make_controller(td, beads_sync_interval_s=600.0)
            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[]),
                mock.patch.object(controller, "collect_local_beads", return_value={"issues": [], "errors": {}}),
                mock.patch.object(controller, "collect_fleet_snapshots", return_value=[]),
                mock.patch.object(controller, "sync_fleet_beads", side_effect=RuntimeError("network down")) as sync_mock,
            ):
                res1 = ctl.tick_proactive(force=True)
                res2 = ctl.tick_proactive(force=True)

            self.assertEqual(sync_mock.call_count, 1)
            self.assertTrue(res1["beads_sync"]["attempted"])
            self.assertFalse(res1["beads_sync"]["ok"])
            self.assertIn("network down", res1["beads_sync"]["error"])
            self.assertEqual(res2["beads_sync"]["reason"], "throttled")
            evs = [ev for ev in ctl.ledger.list_events() if ev.kind == "proactive_beads_sync"]
            self.assertEqual(len(evs), 1)
            self.assertFalse(evs[0].payload["ok"])

    def test_tick_defers_beads_sync_while_git_freshness_thread_alive(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ctl = self._make_controller(td, beads_sync_interval_s=600.0)
            release_ev = threading.Event()
            started_ev = threading.Event()

            def _hold() -> None:
                started_ev.set()
                release_ev.wait(timeout=5.0)

            bg = threading.Thread(target=_hold, daemon=True)
            bg.start()
            self.assertTrue(started_ev.wait(timeout=2.0))
            ctl._git_freshness_thread = bg
            state_path = td / "proactive-beads-sync.json"

            with (
                mock.patch.object(controller, "discover_local_bead_repos", return_value=[]),
                mock.patch.object(controller, "collect_local_beads", return_value={"issues": [], "errors": {}}),
                mock.patch.object(controller, "collect_fleet_snapshots", return_value=[]),
                mock.patch.object(
                    controller,
                    "sync_fleet_beads",
                    return_value={"summary": {"ok": True, "synced_repos": 0, "skipped_no_remote": 0, "failed_repos": 0}},
                ) as sync_mock,
            ):
                res_deferred = ctl.tick_proactive(force=True)
                self.assertEqual(res_deferred["beads_sync"]["reason"], "git_freshness_active")
                self.assertFalse(state_path.exists())
                sync_mock.assert_not_called()

                release_ev.set()
                bg.join(timeout=2.0)

                res_next = ctl.tick_proactive(force=True)
                self.assertTrue(res_next["beads_sync"]["attempted"])
                self.assertTrue(res_next["beads_sync"]["ok"])
                self.assertTrue(state_path.exists())
                sync_mock.assert_called_once()


class TestExecuteProactivePlanMissingIssueRetry(unittest.TestCase):
    def _candidate(self, *, machine: str = "archlinux", repo: str = "thinker", repo_path: str = "/remote/thinker", issue_id: str = "thinker-9g3") -> ProactiveCandidate:
        return ProactiveCandidate(
            issue_id=issue_id,
            title="Sync test",
            priority=1,
            status="open",
            repo=repo,
            repo_path=repo_path,
            machine=machine,
        )

    def _plan(self, cand: ProactiveCandidate) -> ProactiveTickPlan:
        return ProactiveTickPlan(
            skipped=False,
            skip_reason="",
            execution_mode="workers" if cand.machine else "standalone",
            online_workers=(cand.machine,) if cand.machine else (),
            active_lanes=0,
            available_slots=1,
            spawn_actions=(cand,),
            proposals=(),
            release_alerts=(),
        )

    def test_remote_missing_issue_syncs_once_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            cand = self._candidate()
            attempts = {"n": 0}
            sync_calls: list[tuple[str, str]] = []

            def fake_remote(_machine: str, _path: str, issue_id: str) -> dict[str, object]:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError(f"Issue {issue_id} not found")
                return {"lane_id": f"lane-{issue_id}"}

            def fake_sync(canon_repo: str, target_machine: str) -> dict[str, object]:
                sync_calls.append((canon_repo, target_machine))
                return {"summary": {"ok": True, "synced_repos": 1}}

            res = execute_proactive_plan(
                self._plan(cand),
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {},
                spawn_remote_fn=fake_remote,
                sync_beads_fn=fake_sync,
                preflight_admission=False,
            )

            self.assertEqual(attempts["n"], 2)
            self.assertEqual(sync_calls, [("thinker", "archlinux")])
            self.assertEqual(len(res["spawned"]), 1)
            self.assertTrue(res["spawned"][0]["beads_sync_retried"])
            self.assertEqual(res["errors"], [])
            sync_evs = [ev for ev in ledger.list_events() if ev.kind == "proactive_beads_sync"]
            self.assertEqual(len(sync_evs), 1)
            self.assertEqual(sync_evs[0].payload["trigger"], "missing_issue_retry")
            self.assertTrue(sync_evs[0].payload["ok"])
            spawn_evs = [ev for ev in ledger.list_events() if ev.kind == "proactive_spawn"]
            self.assertTrue(spawn_evs[0].payload["beads_sync_retried"])

    def test_persistent_missing_issue_retries_only_once_and_records_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            cand = self._candidate()
            attempts = {"n": 0}
            sync_calls: list[tuple[str, str]] = []

            def fake_remote(_machine: str, _path: str, issue_id: str) -> dict[str, object]:
                attempts["n"] += 1
                raise RuntimeError(f"Issue {issue_id} not found")

            def fake_sync(canon_repo: str, target_machine: str) -> dict[str, object]:
                sync_calls.append((canon_repo, target_machine))
                raise RuntimeError("peer offline")

            res = execute_proactive_plan(
                self._plan(cand),
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {},
                spawn_remote_fn=fake_remote,
                sync_beads_fn=fake_sync,
                preflight_admission=False,
            )

            self.assertEqual(attempts["n"], 2)
            self.assertEqual(sync_calls, [("thinker", "archlinux")])
            self.assertEqual(res["spawned"], [])
            self.assertEqual(len(res["errors"]), 1)
            fail_evs = [ev for ev in ledger.list_events() if ev.kind == "proactive_spawn_failed"]
            self.assertEqual(len(fail_evs), 1)
            sync_evs = [ev for ev in ledger.list_events() if ev.kind == "proactive_beads_sync"]
            self.assertEqual(len(sync_evs), 1)
            self.assertFalse(sync_evs[0].payload["ok"])
            self.assertIn("peer offline", sync_evs[0].payload["error"])

    def test_local_missing_issue_retries_and_non_missing_errors_do_not_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            local_cand = self._candidate(machine="", repo="dotfiles", repo_path="/local/dotfiles", issue_id="dot-1")
            local_attempts = {"n": 0}
            sync_calls: list[tuple[str, str]] = []

            def fake_local(_path: str, issue_id: str) -> dict[str, object]:
                local_attempts["n"] += 1
                if local_attempts["n"] == 1:
                    raise RuntimeError(f"Issue {issue_id} does not exist")
                return {"lane_id": f"lane-{issue_id}"}

            res_local = execute_proactive_plan(
                self._plan(local_cand),
                ledger=ledger,
                spawn_local_fn=fake_local,
                sync_beads_fn=lambda r, m: sync_calls.append((r, m)) or {"summary": {"ok": True}},
                preflight_admission=False,
            )
            self.assertEqual(local_attempts["n"], 2)
            self.assertEqual(sync_calls, [("dotfiles", "")])
            self.assertEqual(len(res_local["spawned"]), 1)

            for err_msg in ("ssh timeout", "No beads database found", "command not found"):
                sync_mock = mock.Mock()
                res_err = execute_proactive_plan(
                    self._plan(self._candidate(issue_id="thinker-err")),
                    ledger=ledger,
                    spawn_local_fn=lambda _p, _i: {},
                    spawn_remote_fn=lambda _m, _p, _i, msg=err_msg: (_ for _ in ()).throw(RuntimeError(msg)),
                    sync_beads_fn=sync_mock,
                    preflight_admission=False,
                )
                sync_mock.assert_not_called()
                self.assertEqual(len(res_err["errors"]), 1)

    def test_queued_proactive_digest_alert_noise_and_auto_resolve(self) -> None:
        from lib.controller import FactoryController
        from lib.herdr_client import HerdrClient

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            cand = self._candidate(issue_id="thinker-q1")
            plan = ProactiveTickPlan(
                skipped=False,
                skip_reason="",
                execution_mode="workers",
                active_lanes=0,
                available_slots=2,
                spawn_actions=(),
                proposals=(cand,),
                release_alerts=(),
            )

            # In watch mode (persistent_queue=True), queued for proactive does NOT open proactive_undelivered.
            execute_proactive_plan(
                plan,
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {},
                notify_agent_fn=lambda _m: {"delivered": False, "queued": True, "target": "proactive"},
                preflight_admission=False,
                persistent_queue=True,
            )
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            # Fallback to CEO still opens proactive_fallback even when queued with persistent_queue=True.
            execute_proactive_plan(
                plan,
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {},
                notify_agent_fn=lambda _m: {"delivered": False, "queued": True, "target": "ceo"},
                preflight_admission=False,
                persistent_queue=True,
            )
            fb_alerts = [a for a in ledger.list_alerts(open_only=True) if a.source == "proactive_fallback"]
            self.assertEqual(len(fb_alerts), 1)

            # One-shot CLI (persistent_queue=False) still opens proactive_undelivered when queued.
            cand2 = self._candidate(issue_id="thinker-q2")
            plan2 = ProactiveTickPlan(
                skipped=False,
                skip_reason="",
                execution_mode="workers",
                active_lanes=0,
                available_slots=2,
                spawn_actions=(),
                proposals=(cand2,),
                release_alerts=(),
            )
            execute_proactive_plan(
                plan2,
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {},
                notify_agent_fn=lambda _m: {"delivered": False, "queued": True, "target": "proactive"},
                preflight_admission=False,
                persistent_queue=False,
            )
            undeliv = [a for a in ledger.list_alerts(open_only=True) if a.source == "proactive_undelivered"]
            self.assertEqual(len(undeliv), 1)

            # Flushing a queued digest resolves proactive_undelivered (but keeps proactive_fallback intact).
            herdr = HerdrClient(dry_run=False)
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=Path(tmp),
                dry_run=False,
            )
            ctl._enqueue_proactive_message("proactive_digest", "PROACTIVE_DIGEST fresh", priority=2)
            with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}):
                self.assertEqual(ctl._flush_proactive_inbox("done"), 1)
            open_sources = [a.source for a in ledger.list_alerts(open_only=True)]
            self.assertNotIn("proactive_undelivered", open_sources)
            self.assertIn("proactive_fallback", open_sources)

            # Direct proactive_digest delivery also auto-resolves open proactive_undelivered alerts.
            ledger.open_alert(
                "Undelivered digest",
                body="pending",
                source="proactive_undelivered",
                dedupe_key="test:undeliv",
            )
            ctl._last_collected_agents = [{"name": "proactive", "pane_id": "t59", "agent_status": "done"}]
            with mock.patch.object(herdr, "agent_prompt", return_value={"started": True}):
                res = ctl._dispatch_or_queue_proactive_message("PROACTIVE_DIGEST direct", key="proactive_digest")
            self.assertTrue(res["delivered"])
            self.assertNotIn("proactive_undelivered", [a.source for a in ledger.list_alerts(open_only=True)])


class TestProactiveAdmissionTighteningB1(unittest.TestCase):
    def _cfg(self, **overrides) -> ProactiveConfig:
        base = {
            "enabled": True,
            "mode": "propose_and_labeled",
            "max_auto_lanes": 2,
            "max_proposals_per_tick": 3,
            "preflight_admission": True,
            "master_spawn_policy": "always",
            "master_max_auto_lanes": 2,
        }
        base.update(overrides)
        return ProactiveConfig(**base)

    def _cand(
        self,
        issue_id: str,
        *,
        title: str = "Fix bug",
        repo: str = "ansible",
        repo_path: str = "/tmp/ansible",
        machine: str = "",
        priority: int = 1,
        status: str = "open",
        labels: tuple[str, ...] = ("auto-factory",),
        created_at: str = "2026-12-20T00:00:00Z",
        updated_at: str = "2026-12-20T00:00:00Z",
        description: str = "",
        notes: str = "",
        blocked_by: tuple[str, ...] = (),
        dependency_count: int = 0,
    ) -> ProactiveCandidate:
        return ProactiveCandidate(
            issue_id=issue_id,
            title=title,
            priority=priority,
            status=status,
            repo=repo,
            repo_path=repo_path,
            machine=machine,
            labels=labels,
            created_at=created_at,
            updated_at=updated_at,
            description=description,
            notes=notes,
            blocked_by=blocked_by,
            dependency_count=dependency_count,
        )

    def _triage(
        self,
        cand: ProactiveCandidate,
        *,
        verdict: str = "manual_decision",
        snooze_until: float = 0.0,
        triaged_at: float = 1000.0,
        meta: dict | None = None,
        reason: str = "",
        evidence: str = "",
    ) -> ProactiveTriageRecord:
        return ProactiveTriageRecord(
            dedupe_key=cand.dedupe_key(),
            issue_id=cand.issue_id,
            repo=cand.repo,
            machine=cand.machine,
            verdict=verdict,
            reason=reason,
            evidence=evidence,
            bead_updated_at=cand.updated_at,
            triaged_at=triaged_at,
            snooze_until=snooze_until,
            meta=meta or {},
        )

    def test_beads_dependency_count_and_fresh_snapshot(self) -> None:
        issue = _issue_from_dict(
            {"id": "ansible-qmm1.4", "title": "Step 4", "status": "open", "dependency_count": 3},
            repo="ansible",
            repo_path="/tmp/ansible",
        )
        self.assertEqual(issue.dependency_count, 3)

        cands = gather_proactive_candidates(
            {"repo_paths": [], "issues": [issue], "closed_issues": {"ansible:ansible-qmm1.1": "2026-12-20T01:00:00Z"}},
            remote_snapshots=[
                RemoteHostSnapshot(
                    machine="archlinux",
                    role="worker",
                    ok=True,
                    state="online",
                    beads_snapshot={
                        "issues": [
                            _issue_from_dict(
                                {"id": "ansible-qmm1.5", "title": "Step 5", "status": "open", "dependency_count": 2},
                                repo="archlinux/ansible",
                                repo_path="archlinux:/remote/ansible",
                            )
                        ],
                        "closed_issues": {"ansible:ansible-qmm1.1": "2026-12-20T02:00:00Z"},
                    },
                )
            ],
        )
        by_id = {c.issue_id: c for c in cands}
        self.assertEqual(by_id["ansible-qmm1.4"].dependency_count, 3)
        self.assertEqual(by_id["ansible-qmm1.5"].dependency_count, 2)
        merged = merge_proactive_closed_issues(
            {"closed_issues": {"ansible:ansible-qmm1.1": "2026-12-20T01:00:00Z"}},
            [
                RemoteHostSnapshot(
                    machine="archlinux",
                    role="worker",
                    ok=True,
                    state="online",
                    beads_snapshot={"closed_issues": {"ansible:ansible-qmm1.1": "2026-12-20T02:00:00Z"}},
                )
            ],
        )
        self.assertEqual(merged["ansible:ansible-qmm1.1"], "2026-12-20T02:00:00Z")

        import subprocess

        def fake_ok(cmd, **_kwargs):
            payload = [
                {
                    "id": "ansible-qmm1.4",
                    "status": "OPEN",
                    "title": "Step 4",
                    "description": "Deploy step 4",
                    "notes": "Wait for step 3",
                    "labels": [{"name": "auto-factory"}, "ops"],
                    "parent": "ansible-qmm1",
                    "dependencies": [
                        {"id": "ansible-qmm1", "dependency_type": "parent-child", "status": "open"},
                        {"id": "ansible-qmm1.3", "dependency_type": "blocks", "status": "open"},
                    ],
                    "blocked_by": ["ansible-qmm1.3"],
                }
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        snap, err = get_fresh_bead_snapshot("/tmp/ansible", "ansible-qmm1.4", run_fn=fake_ok)
        self.assertIsNone(err)
        assert snap is not None
        self.assertEqual(
            set(snap.keys()),
            {"id", "status", "title", "description", "notes", "labels", "parent", "dependencies", "blocked_by"},
        )
        self.assertEqual(snap["status"], "open")
        self.assertEqual(snap["labels"], ["auto-factory", "ops"])
        self.assertEqual(snap["notes"], "Wait for step 3")

        def fake_fail(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="db unavailable")

        snap_fail, err_fail = get_fresh_bead_snapshot("/tmp/ansible", "ansible-qmm1.4", run_fn=fake_fail)
        self.assertIsNone(snap_fail)
        self.assertIn("db unavailable", err_fail or "")

        def fake_bad_json(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="{not-json", stderr="")

        snap_bad, err_bad = get_fresh_bead_snapshot("/tmp/ansible", "ansible-qmm1.4", run_fn=fake_bad_json)
        self.assertIsNone(snap_bad)
        self.assertIn("malformed", err_bad or "")

        def fake_timeout(_cmd, **_kwargs):
            raise subprocess.TimeoutExpired(cmd="bd", timeout=1)

        snap_to, err_to = get_fresh_bead_snapshot("/tmp/ansible", "ansible-qmm1.4", run_fn=fake_timeout)
        self.assertIsNone(snap_to)
        self.assertTrue(bool(err_to))

    def test_dependency_gate_blocks_open_prereq_ignores_parent_child_and_unparks(self) -> None:
        cand = self._cand("ansible-qmm1.4", title="Roll out step 4", blocked_by=())
        raw_blocked = {
            "id": "ansible-qmm1.4",
            "status": "open",
            "parent": "ansible-qmm1",
            "dependencies": [
                {"id": "ansible-qmm1", "dependency_type": "parent-child", "status": "open"},
                {"id": "ansible-qmm1.9", "dependency_type": "related", "status": "open"},
                {"id": "ansible-qmm1.8", "dependency_type": "discovered-from", "status": "open"},
                {"id": "ansible-qmm1.3", "dependency_type": "blocks", "status": "open"},
                {"id": "ansible-qmm1.2", "dependency_type": "blocks", "status": "closed"},
                {"id": "ansible-qmm1.4", "dependency_type": "blocks", "status": "open"},
                {"id": "ansible-qmm1.7", "dependency_type": "blocks"},
            ],
            "dependents": [{"id": "ansible-qmm1.5", "dependency_type": "blocks", "status": "open"}],
        }
        self.assertEqual(extract_open_blocking_dependencies(cand, raw_bead=raw_blocked), ("ansible-qmm1.3",))
        res_blocked = check_bead_dependencies(cand, raw_bead=raw_blocked)
        self.assertFalse(res_blocked.admitted)
        self.assertEqual(res_blocked.category, "blocked_by_dependency")
        self.assertEqual(res_blocked.triage_verdict, "manual_decision")
        self.assertEqual(res_blocked.blocking_dependencies, ("ansible-qmm1.3",))

        res_closed_via_map = check_bead_dependencies(
            self._cand("ansible-qmm1.4", blocked_by=("ansible-qmm1.3",)),
            closed_issues={"ansible:ansible-qmm1.3": "2026-12-21T00:00:00Z"},
        )
        self.assertTrue(res_closed_via_map.admitted)

        raw_unblocked = {
            "id": "ansible-qmm1.4",
            "status": "open",
            "parent": "ansible-qmm1",
            "dependencies": [
                {"id": "ansible-qmm1", "dependency_type": "parent-child", "status": "open"},
                {"id": "ansible-qmm1.3", "dependency_type": "blocks", "status": "closed"},
            ],
        }
        self.assertTrue(check_bead_dependencies(cand, raw_bead=raw_unblocked).admitted)

        next_eligible = self._cand("ansible-free", title="Unblocked fix", priority=2)
        plan = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=1, master_max_auto_lanes=1),
            candidates=[cand, next_eligible],
            lanes=[],
            bead_detail_fn=lambda c: raw_blocked if c.issue_id == "ansible-qmm1.4" else None,
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["ansible-free"])
        self.assertEqual(len(plan.admission_deferred), 1)
        self.assertEqual(plan.admission_deferred[0]["category"], "blocked_by_dependency")
        self.assertEqual(plan.admission_deferred[0]["blocking_dependencies"], ["ansible-qmm1.3"])
        self.assertNotIn("ansible-qmm1.4", [c.issue_id for c in plan.proposals])

        snoozed_triage = self._triage(
            cand,
            snooze_until=5000.0,
            meta={
                "auto_admission": True,
                "admission_category": "blocked_by_dependency",
                "blocking_dependency_ids": ["ansible-qmm1.3"],
            },
        )
        plan_still_snoozed = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=1, master_max_auto_lanes=1),
            candidates=[cand],
            lanes=[],
            triage_records=[snoozed_triage],
            closed_issues={},
            now=2000.0,
        )
        self.assertEqual(plan_still_snoozed.spawn_actions, ())

        plan_unparked = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=1, master_max_auto_lanes=1),
            candidates=[cand],
            lanes=[],
            triage_records=[snoozed_triage],
            closed_issues={"ansible:ansible-qmm1.3": "2026-12-21T00:00:00Z"},
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_unparked.spawn_actions], ["ansible-qmm1.4"])

    def test_preflight_single_probe_and_remote_local_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "ansible"
            (repo_dir / ".beads").mkdir(parents=True)
            cand_local = self._cand("ansible-qmm1.4", repo_path=str(repo_dir))
            snap_payload = {
                "id": "ansible-qmm1.4",
                "status": "open",
                "title": "Step 4",
                "description": "",
                "notes": "Not fixable via ansible PR; belongs in another repo",
                "labels": [],
                "parent": "ansible-qmm1",
                "dependencies": [],
                "blocked_by": [],
            }
            with mock.patch("lib.proactive.get_fresh_bead_snapshot", return_value=(snap_payload, None)) as mock_snap:
                res = run_pre_spawn_admission_preflight(cand_local, require_beads=True)
                mock_snap.assert_called_once_with(str(repo_dir), "ansible-qmm1.4", timeout=8.0)
            self.assertFalse(res.admitted)
            self.assertEqual(res.category, "manual_or_wrong_repo")

            cand_remote = self._cand(
                "ansible-qmm1.4",
                repo="archlinux/ansible",
                repo_path="archlinux:/remote/ansible",
                machine="archlinux",
            )
            blocked_snap = {
                "id": "ansible-qmm1.4",
                "status": "open",
                "title": "Step 4",
                "description": "",
                "notes": "",
                "labels": [],
                "parent": "ansible-qmm1",
                "dependencies": [{"id": "ansible-qmm1.3", "dependency_type": "blocks", "status": "open"}],
                "blocked_by": [],
            }
            with mock.patch("lib.proactive.get_fresh_bead_snapshot", return_value=(blocked_snap, None)) as mock_snap, mock.patch(
                "lib.proactive.run_remote_factory_json"
            ) as mock_ssh:
                res_remote = run_pre_spawn_admission_preflight(
                    cand_remote,
                    target_machine="archlinux",
                    local_issue_paths={("ansible", "ansible-qmm1.4"): str(repo_dir)},
                    allow_remote_probe=False,
                    require_beads=True,
                )
                mock_snap.assert_called_once_with(str(repo_dir), "ansible-qmm1.4", timeout=8.0)
                mock_ssh.assert_not_called()
            self.assertFalse(res_remote.admitted)
            self.assertEqual(res_remote.category, "blocked_by_dependency")

    def test_duplicate_kube_alert_gate_cross_cluster_family_precedence_and_non_alerts(self) -> None:
        self.assertIsNone(
            parse_kube_alert_identity(
                "[kube/bay] RenovateChartOutdated (apps/grafana)",
                repo="kube-lvl47",
            )
        )
        self.assertIsNone(
            parse_kube_alert_identity(
                "[kube/bay] HarborCriticalVulnerabilities (harbor/app)",
                repo="kube-lvl47",
            )
        )
        self.assertIsNone(
            parse_kube_alert_identity(
                "[kube/bay] EtcdWalFsyncVerySlow (kube-system/192.168.10.13:2381)",
                labels=("cve-lever",),
                repo="kube-lvl47",
            )
        )
        self.assertIsNone(
            parse_kube_alert_identity(
                "[kube/bay] NodeDown (monitoring/cluster)",
                repo="kube-lvl47",
            )
        )

        bay_krqeg = self._cand(
            "kube-krqeg",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] HostOutOfMemory (monitoring/100.64.0.17:9100)",
            created_at="2026-12-20T01:00:00Z",
        )
        vas_jdusc = self._cand(
            "kube-jdusc",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/vas] HostOutOfMemory (monitoring/100.64.0.17:9100)",
            created_at="2026-12-20T02:00:00Z",
        )
        plan_cc = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[vas_jdusc, bay_krqeg],
            lanes=[],
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_cc.spawn_actions], ["kube-krqeg"])
        self.assertEqual(len(plan_cc.admission_deferred), 1)
        self.assertEqual(plan_cc.admission_deferred[0]["issue_id"], "kube-jdusc")
        self.assertEqual(plan_cc.admission_deferred[0]["duplicate_of"], "kube-krqeg")

        etcd_primary = self._cand(
            "kube-849ie",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdWalFsyncVerySlow (kube-system/192.168.10.13:2381)",
            created_at="2026-12-20T01:00:00Z",
        )
        etcd_secondary = self._cand(
            "kube-q9tt3",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdBackendCommitSlow (kube-system/192.168.10.13:2381)",
            created_at="2026-12-20T02:00:00Z",
        )
        etcd_other_host = self._cand(
            "kube-other",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdBackendCommitSlow (kube-system/192.168.10.11:2381)",
            created_at="2026-12-20T03:00:00Z",
        )
        pod_a = self._cand(
            "kube-poda",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] KubePodCrashLooping (apps/api-0)",
        )
        pod_b = self._cand(
            "kube-podb",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] KubePodCrashLooping (apps/worker-0)",
        )
        res_dup = check_duplicate_kube_alert(
            etcd_secondary,
            all_candidates=[etcd_primary, etcd_secondary, etcd_other_host, pod_a, pod_b],
            now=2000.0,
        )
        self.assertFalse(res_dup.admitted)
        self.assertEqual(res_dup.duplicate_of, "kube-849ie")
        self.assertTrue(
            check_duplicate_kube_alert(
                etcd_primary,
                all_candidates=[etcd_primary, etcd_secondary],
                now=2000.0,
            ).admitted
        )
        self.assertTrue(
            check_duplicate_kube_alert(
                etcd_other_host,
                all_candidates=[etcd_primary, etcd_other_host],
                now=2000.0,
            ).admitted
        )
        self.assertTrue(
            check_duplicate_kube_alert(
                pod_b,
                all_candidates=[pod_a, pod_b],
                now=2000.0,
            ).admitted
        )

        hq_alert = AlertRecord(
            alert_id="al-1",
            lane_id=None,
            source="kube_watch",
            title="[kube-watch] [kube/bay] EtcdWalFsyncVerySlow (kube-system/192.168.10.13:2381)",
            body="kube-alert:bay:EtcdWalFsyncVerySlow:kube-system:192.168.10.13:2381 bead kube-849ie",
            sound=None,
            status="open",
            created_at=1500.0,
            updated_at=1500.0,
            issue_id="kube-849ie",
            repo="kube-lvl47",
        )
        self.assertFalse(
            check_duplicate_kube_alert(etcd_secondary, open_alerts=[hq_alert], now=2000.0).admitted
        )

        stale_peer_triage = self._triage(bay_krqeg, verdict="stale", snooze_until=5000.0)
        self.assertTrue(
            check_duplicate_kube_alert(
                vas_jdusc,
                all_candidates=[bay_krqeg, vas_jdusc],
                triage_records=[stale_peer_triage],
                now=2000.0,
            ).admitted
        )

        cycle_triage_primary = self._triage(
            bay_krqeg,
            verdict="manual_decision",
            snooze_until=5000.0,
            meta={
                "auto_admission": True,
                "admission_category": "duplicate_kube_alert",
                "duplicate_of_issue_id": "kube-jdusc",
            },
        )
        self.assertTrue(
            check_duplicate_kube_alert(
                vas_jdusc,
                all_candidates=[bay_krqeg, vas_jdusc],
                triage_records=[cycle_triage_primary],
                now=2000.0,
            ).admitted
        )

        dup_snoozed = self._triage(
            vas_jdusc,
            verdict="manual_decision",
            snooze_until=5000.0,
            meta={
                "auto_admission": True,
                "admission_category": "duplicate_kube_alert",
                "duplicate_of_issue_id": "kube-krqeg",
            },
        )
        plan_dup_unpark = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[vas_jdusc],
            lanes=[],
            triage_records=[dup_snoozed],
            closed_issues={"kube-lvl47:kube-krqeg": "2026-12-21T00:00:00Z"},
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_dup_unpark.spawn_actions], ["kube-jdusc"])

    def test_kube_alert_backtick_fingerprint_prefix_cluster_ns_and_self_alert_dedupe(self) -> None:
        fp_ident = parse_kube_alert_identity(
            "Host alert",
            description="Fingerprint: `kube-alert:bay:EtcdWalFsyncVerySlow:cluster:192.168.10.13:2381`",
            repo="kube-lvl47",
        )
        title_only_ident = parse_kube_alert_identity(
            "[kube/bay] EtcdWalFsyncVerySlow (cluster/192.168.10.13:2381)",
            repo="kube-lvl47",
        )
        self.assertIsNotNone(fp_ident)
        self.assertIsNotNone(title_only_ident)
        assert fp_ident is not None and title_only_ident is not None
        self.assertEqual(fp_ident["host_key"], "192.168.10.13")
        self.assertEqual(fp_ident["target"], "192.168.10.13")
        self.assertEqual(fp_ident["host_key"], title_only_ident["host_key"])
        self.assertEqual(
            fp_ident["fingerprint"],
            "kube-alert:bay:EtcdWalFsyncVerySlow:cluster:192.168.10.13:2381",
        )

        etcd_fp_cand = self._cand(
            "kube-849ie",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="Etcd latency",
            description="Fingerprint: `kube-alert:bay:EtcdWalFsyncVerySlow:cluster:192.168.10.13:2381`",
            created_at="2026-12-20T01:00:00Z",
        )
        etcd_title_peer = self._cand(
            "kube-q9tt3",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdBackendCommitSlow (cluster/192.168.10.13:2381)",
            created_at="2026-12-20T02:00:00Z",
        )
        self.assertFalse(
            check_duplicate_kube_alert(
                etcd_title_peer,
                all_candidates=[etcd_fp_cand, etcd_title_peer],
                now=2000.0,
            ).admitted
        )

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "kube-lvl47"
            (repo_dir / ".beads").mkdir(parents=True)
            notes_fp_cand = self._cand(
                "kube-notes-dup",
                repo="kube-lvl47",
                repo_path=str(repo_dir),
                title="Follow-up alert",
                created_at="2026-12-20T03:00:00Z",
            )
            notes_snap = {
                "id": "kube-notes-dup",
                "status": "open",
                "title": "Follow-up alert",
                "description": "",
                "notes": "Fingerprint: `kube-alert:bay:EtcdWalFsyncVerySlow:cluster:192.168.10.13:2381`",
                "labels": [],
                "parent": "",
                "dependencies": [],
                "blocked_by": [],
            }
            with mock.patch("lib.proactive.get_fresh_bead_snapshot", return_value=(notes_snap, None)):
                res_notes = run_pre_spawn_admission_preflight(
                    notes_fp_cand,
                    all_candidates=[etcd_fp_cand, notes_fp_cand],
                    now=2000.0,
                )
            self.assertFalse(res_notes.admitted)
            self.assertEqual(res_notes.category, "duplicate_kube_alert")
            self.assertEqual(res_notes.duplicate_of, "kube-849ie")

        prefixed_no_ns = parse_kube_alert_identity(
            "[proactive] [kube/bay] NodeDown (bay-plane2)",
            repo="kube-lvl47",
        )
        cluster_no_port = parse_kube_alert_identity(
            "[kube/bay] NodeDown (cluster/bay-plane2)",
            repo="kube-lvl47",
        )
        cluster_with_port = parse_kube_alert_identity(
            "[kube/bay] NodeDown (cluster/bay-plane2:9100)",
            repo="kube-lvl47",
        )
        self.assertIsNotNone(prefixed_no_ns)
        self.assertIsNotNone(cluster_no_port)
        self.assertIsNotNone(cluster_with_port)
        assert prefixed_no_ns is not None and cluster_no_port is not None and cluster_with_port is not None
        self.assertEqual(prefixed_no_ns["host_key"], "bay-plane2")
        self.assertEqual(cluster_no_port["host_key"], "bay-plane2")
        self.assertEqual(cluster_with_port["host_key"], "bay-plane2")
        self.assertEqual(cluster_no_port["target"], cluster_with_port["target"])
        self.assertIsNone(
            parse_kube_alert_identity(
                "[proactive] [kube/bay] NodeDown (see details)",
                repo="kube-lvl47",
            )
        )

        self_alert_by_dedupe = AlertRecord(
            alert_id="al-self",
            lane_id=None,
            source="kube_watch",
            title="[proactive] [kube/bay] EtcdWalFsyncVerySlow (cluster/192.168.10.13:2381)",
            body="Alert active without bead id in body",
            sound=None,
            status="open",
            created_at=1500.0,
            updated_at=1500.0,
            issue_id="",
            repo="kube-lvl47",
            dedupe_key="kube-lvl47:kube-849ie",
        )
        self.assertTrue(
            check_duplicate_kube_alert(
                etcd_fp_cand,
                open_alerts=[self_alert_by_dedupe],
                now=2000.0,
            ).admitted
        )
        self.assertFalse(
            check_duplicate_kube_alert(
                etcd_title_peer,
                open_alerts=[self_alert_by_dedupe],
                now=2000.0,
            ).admitted
        )

    def test_dependency_epic_entry_and_deduped_closed_peers_in_tick(self) -> None:
        task_cand = ProactiveCandidate(
            issue_id="ansible-qmm1.4",
            title="Step 4",
            priority=1,
            status="open",
            repo="ansible",
            repo_path="/tmp/ansible",
            labels=("auto-factory",),
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:00:00Z",
            issue_type="task",
        )
        raw_epic_dep = {
            "id": "ansible-qmm1.4",
            "status": "open",
            "issue_type": "task",
            "dependencies": [
                {"id": "ansible-qmm1", "issue_type": "epic", "status": "open"},
                {"id": "ansible-qmm2", "type": "epic", "status": "open"},
            ],
        }
        self.assertEqual(extract_open_blocking_dependencies(task_cand, raw_bead=raw_epic_dep), ())
        self.assertTrue(check_bead_dependencies(task_cand, raw_bead=raw_epic_dep).admitted)

        raw_untyped_prereq = {
            "id": "ansible-qmm1.4",
            "status": "open",
            "issue_type": "task",
            "dependencies": [
                {"id": "ansible-qmm1.3", "dependency_type": "blocks"},
            ],
        }
        prereq_open = self._cand("ansible-qmm1.3", status="open", updated_at="2026-12-20T00:00:00Z")
        plan_dep_blocked = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[task_cand, prereq_open],
            lanes=[],
            bead_detail_fn=lambda c: raw_untyped_prereq if c.issue_id == "ansible-qmm1.4" else None,
            now=2000.0,
        )
        self.assertNotIn("ansible-qmm1.4", [c.issue_id for c in plan_dep_blocked.spawn_actions])
        self.assertEqual(plan_dep_blocked.admission_deferred[0]["blocking_dependencies"], ["ansible-qmm1.3"])

        prereq_closed_newer = self._cand("ansible-qmm1.3", status="closed", updated_at="2026-12-21T00:00:00Z")
        task_blocked_by = ProactiveCandidate(
            issue_id="ansible-qmm1.4",
            title="Step 4",
            priority=1,
            status="open",
            repo="ansible",
            repo_path="/tmp/ansible",
            labels=("auto-factory",),
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:00:00Z",
            blocked_by=("ansible-qmm1.3",),
        )
        plan_dep_closed = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[task_blocked_by, prereq_open, prereq_closed_newer],
            lanes=[],
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_dep_closed.spawn_actions], ["ansible-qmm1.4"])

        stale_open_peer = self._cand(
            "kube-849ie",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdWalFsyncVerySlow (cluster/192.168.10.13:2381)",
            status="open",
            created_at="2026-12-20T01:00:00Z",
            updated_at="2026-12-20T01:00:00Z",
        )
        closed_peer_newer = self._cand(
            "kube-849ie",
            repo="kube-lvl47",
            repo_path="archlinux:/remote/kube-lvl47",
            machine="archlinux",
            title="[kube/bay] EtcdWalFsyncVerySlow (cluster/192.168.10.13:2381)",
            status="closed",
            created_at="2026-12-20T01:00:00Z",
            updated_at="2026-12-21T01:00:00Z",
        )
        active_peer = self._cand(
            "kube-q9tt3",
            repo="kube-lvl47",
            repo_path="/tmp/kube-lvl47",
            title="[kube/bay] EtcdBackendCommitSlow (cluster/192.168.10.13:2381)",
            status="open",
            created_at="2026-12-20T02:00:00Z",
            updated_at="2026-12-20T02:00:00Z",
        )
        plan_peer_closed_multi = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[stale_open_peer, closed_peer_newer, active_peer],
            lanes=[],
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_peer_closed_multi.spawn_actions], ["kube-q9tt3"])

        plan_peer_closed_map = evaluate_proactive_tick(
            self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[stale_open_peer, active_peer],
            lanes=[],
            closed_issues={"kube-lvl47:kube-849ie": "2026-12-21T01:00:00Z"},
            now=2000.0,
        )
        self.assertEqual([c.issue_id for c in plan_peer_closed_map.spawn_actions], ["kube-q9tt3"])

        stale_peer_triage = self._triage(
            stale_open_peer,
            verdict="manual_decision",
            snooze_until=5000.0,
            meta={"auto_admission": True, "admission_category": "duplicate_kube_alert"},
        )
        self.assertTrue(
            check_duplicate_kube_alert(
                active_peer,
                all_candidates=[stale_open_peer, active_peer],
                triage_records=[stale_peer_triage],
                closed_issues={"kube-lvl47:kube-849ie": "2026-12-21T01:00:00Z"},
                now=2000.0,
            ).admitted
        )

    def test_manual_or_wrong_repo_filter_and_no_false_positives(self) -> None:
        ssd = self._cand("hw-1", title="P4 physical SSD swap on node-3")
        win = self._cand("win-1", title="Fix dual-boot Windows runner setup")
        umb = self._cand("umb-1", title="Clean up gitignored umbrella repo")
        lbl = self._cand("lbl-1", title="Audit config", labels=("auto-factory", "manual-only", "wrong-repo"))
        notes_only = self._cand(
            "kube-n1",
            repo="kube-lvl47",
            title="Host kernel cleanup",
            notes="Not fixable via kube-lvl47 PR; OS management lives in ~/ansible, not kube-lvl47",
        )

        self.assertIn("physical_hardware", detect_manual_or_wrong_repo_markers(ssd))
        self.assertIn("external_windows_host", detect_manual_or_wrong_repo_markers(win))
        self.assertIn("umbrella_repo", detect_manual_or_wrong_repo_markers(umb))
        self.assertEqual(set(detect_manual_or_wrong_repo_markers(lbl)), {"manual_only", "wrong_repo"})
        self.assertTrue(
            {"manual_only", "wrong_repo"}.issubset(set(detect_manual_or_wrong_repo_markers(notes_only)))
        )

        for ok_cand in (
            self._cand("ok-1", title="Extend soak window to 48h"),
            self._cand("ok-2", title="Fix window resize glitch in terminal"),
            self._cand("ok-3", title="Handle Windows-style CRLF in parser"),
            self._cand("ok-4", title="Fix fstrim timer schedule"),
            self._cand("ok-5", title="Fix hardware_smoke.py retry check"),
            self._cand(
                "ok-6",
                title="Update manual testing docs",
                description="Resolve via GitOps PR or documented operator procedure.",
            ),
        ):
            self.assertEqual(detect_manual_or_wrong_repo_markers(ok_cand), (), ok_cand.title)

        desktop_cand = self._cand(
            "desk-1",
            title="Fix PipeWire audio routing on Hyprland",
            labels=("auto-factory", "gpu", "hardware"),
        )
        self.assertEqual(detect_manual_or_wrong_repo_markers(desktop_cand), ())
        self.assertTrue(bool(detect_desktop_hardware_requirements(desktop_cand)))

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(Path(tmp) / "factory.db")
            plan = evaluate_proactive_tick(
                self._cfg(max_auto_lanes=2, master_max_auto_lanes=2),
                candidates=[ssd, notes_only],
                lanes=[],
                now=2000.0,
            )
            self.assertEqual(plan.spawn_actions, ())
            self.assertEqual(plan.proposals, ())
            self.assertEqual(len(plan.admission_deferred), 2)
            exec_res = execute_proactive_plan(
                plan,
                ledger=ledger,
                spawn_local_fn=lambda _p, _i: {"lane_id": "should-not-spawn"},
                now=2000.0,
            )
            self.assertEqual(exec_res["spawned"], [])
            triages = {r.issue_id: r for r in ledger.list_proactive_triage()}
            self.assertEqual(triages["hw-1"].verdict, "manual_decision")
            self.assertTrue(triages["hw-1"].meta.get("auto_admission"))
            self.assertEqual(triages["hw-1"].meta.get("admission_category"), "manual_or_wrong_repo")

    def test_kill_switch_and_fail_open_exceptions(self) -> None:
        blocked = self._cand("ansible-qmm1.4", blocked_by=("ansible-qmm1.3",))
        manual = self._cand("hw-1", title="P4 physical SSD swap")
        plan_off = evaluate_proactive_tick(
            self._cfg(preflight_admission=False, max_auto_lanes=2, master_max_auto_lanes=2),
            candidates=[blocked, manual],
            lanes=[],
            now=2000.0,
        )
        self.assertEqual({c.issue_id for c in plan_off.spawn_actions}, {"ansible-qmm1.4", "hw-1"})

        clean_cand = self._cand("dot-1", repo="dotfiles", repo_path="/tmp/dotfiles", title="Fix real code bug")
        res_detail_err = run_pre_spawn_admission_preflight(
            clean_cand,
            require_beads=False,
            bead_detail_fn=lambda _c: (_ for _ in ()).throw(RuntimeError("bd crashed")),
        )
        self.assertTrue(res_detail_err.admitted)
        res_status_err = run_pre_spawn_admission_preflight(
            clean_cand,
            require_beads=False,
            bead_status_fn=lambda _c: (_ for _ in ()).throw(RuntimeError("bd timeout")),
        )
        self.assertTrue(res_status_err.admitted)


if __name__ == "__main__":
    unittest.main()
