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
from lib.capabilities import HostCapabilities  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import FleetConfig, RemoteHostSnapshot  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.proactive import (  # noqa: E402
    DEFAULT_BEADS_SYNC_INTERVAL_S,
    ProactiveCandidate,
    ProactiveConfig,
    ProactiveTickPlan,
    execute_proactive_plan,
    load_proactive_config,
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


if __name__ == "__main__":
    unittest.main()
