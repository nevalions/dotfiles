"""Unit tests for headless herdr-core fallback, machine scoping, and Federated Master HQ fleet."""

from __future__ import annotations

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
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL_PATH = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib import controller, dashboard, fleet, herdr_backends, proactive  # noqa: E402
from lib.beads import (  # noqa: E402
    BeadIssue,
    canonical_repo_name,
    file_bead,
    is_missing_issue_error,
    list_dolt_remotes,
    probe_remote_dolt_ref,
    sync_local_beads_repos,
    sync_local_repo_dolt,
)
from lib.capabilities import (  # noqa: E402
    DEFAULT_PROBE_TOOLS,
    HostCapabilities,
    RepoCapability,
    check_repo_capability,
    format_capabilities_text,
    has_docker_registry_auth,
    probe_docker_daemon,
    probe_host_capabilities,
)
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import (  # noqa: E402
    FleetConfig,
    FleetMachine,
    RemoteHostSnapshot,
    build_local_snapshot,
    build_remote_exec_argv,
    collect_fleet_snapshots,
    compute_beads_drift_report,
    deserialize_remote_snapshot,
    discover_hc_machines,
    enrich_fleet_agents,
    format_agent_summary_line,
    format_fleet_agents_text,
    format_fleet_status_text,
    format_fleet_sync_beads_text,
    list_fleet_agents,
    load_cached_fleet_snapshots,
    load_fleet_config,
    merge_beads_snapshots,
    relay_ceo_packet_to_master,
    resolve_fleet_max_lanes,
    resolve_hc_binary,
    resolve_max_lanes,
    save_fleet_config,
    summarize_fleet_agents,
    sync_fleet_beads,
    sync_master_fleet_config,
)
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    ProactiveConfig,
    canonical_dedupe_key,
    dedupe_proactive_candidates,
    evaluate_proactive_tick,
    execute_proactive_plan,
    gather_proactive_candidates,
    is_epic_issue,
    is_in_quiet_hours,
    load_proactive_config,
    reconcile_proactive_proposals,
    reconcile_stale_alerts,
    release_alert_dedupe_key,
    release_alert_triage_id,
    save_proactive_config,
)
from lib.herdr_backends import HerdrAppBackend, HerdrError, detect_herdr_backend  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.ledger import (  # noqa: E402
    EventRecord,
    FactoryLedger,
    LaneRecord,
    ProactiveTriageRecord,
    ReleaseRecord,
    extract_alert_bead_refs,
)
from lib.repo_policy import RepoPolicy  # noqa: E402

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-fleet-env-")
    base = Path(_TEST_ENV_TMPDIR.name)
    overrides = {
        "FACTORY_FLEET_CONFIG": str(base / "fleet.json"),
        "FACTORY_PROACTIVE_CONFIG": str(base / "proactive.json"),
        "FACTORY_KUBE_WATCH_CONFIG": str(base / "kube-watch.json"),
        "FACTORY_WIKI_CONFIG": str(base / "wiki.json"),
        "FACTORY_EXPERIMENTS_CONFIG": str(base / "experiments.json"),
    }
    _TEST_ENV_PATCH = mock.patch.dict(os.environ, overrides)
    _TEST_ENV_PATCH.start()
    for key in (
        "FACTORY_FLEET_ROLE",
        "FACTORY_MASTER",
        "FACTORY_PROACTIVE_ENABLED",
        "FACTORY_KUBE_WATCH_ENABLED",
    ):
        os.environ.pop(key, None)


def tearDownModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    if _TEST_ENV_PATCH is not None:
        _TEST_ENV_PATCH.stop()
        _TEST_ENV_PATCH = None
    if _TEST_ENV_TMPDIR is not None:
        _TEST_ENV_TMPDIR.cleanup()
        _TEST_ENV_TMPDIR = None


def _load_factory_ctl_module():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_fleet_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestHeadlessAndMachineScopedBackend(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.meta_path = Path(self._tmp.name) / "workspace-metadata" / "spaces.json"

    def test_detect_herdr_backend_falls_back_to_hc_probe(self) -> None:
        with mock.patch.object(herdr_backends, "find_tui_socket", return_value=None):
            self.assertEqual(
                detect_herdr_backend(
                    env={},
                    app_probe=lambda _: False,
                    hc_probe=lambda _: True,
                ),
                "app",
            )
            self.assertEqual(
                detect_herdr_backend(
                    env={},
                    app_probe=lambda _: False,
                    hc_probe=lambda _: False,
                ),
                "tui",
            )

    def test_is_inside_herdr_supports_factory_herdr_attach_env(self) -> None:
        backend = HerdrAppBackend(metadata_path=self.meta_path)
        clean_env = {k: v for k, v in os.environ.items() if k not in ("HC_TERMINAL_ID", "FACTORY_HERDR_ATTACH")}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            self.assertFalse(backend.is_inside_herdr())
        with mock.patch.dict(os.environ, {**clean_env, "FACTORY_HERDR_ATTACH": "1"}, clear=True):
            self.assertTrue(backend.is_inside_herdr())

    def test_ls_spaces_filters_by_machine(self) -> None:
        mixed_spaces = [
            {"id": "sp1", "name": "factory-hq", "machine": None, "active": True, "tabs": []},
            {"id": "asus-nix/sp9", "name": "factory-hq", "machine": "asus-nix", "active": False, "tabs": []},
        ]
        local_backend = HerdrAppBackend(metadata_path=self.meta_path)
        remote_backend = HerdrAppBackend(metadata_path=self.meta_path, machine="asus-nix")
        with mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": mixed_spaces}):
            local_ws = local_backend.workspace_list()
            remote_ws = remote_backend.workspace_list()
        self.assertEqual([w["workspace_id"] for w in local_ws], ["sp1"])
        self.assertEqual([w["workspace_id"] for w in remote_ws], ["asus-nix/sp9"])

    def test_headless_hc_doc_lifecycle(self) -> None:
        backend = HerdrAppBackend(app_binary="herdr-app", hc_binary="hc", metadata_path=self.meta_path)
        doc_store: dict[str, object] = {"value": {"spaces": []}, "version": 1}
        term_seq = [0]
        killed: list[str] = []

        def fake_rpc(method: str, params: dict | None = None, *, timeout: float = 10.0) -> dict:
            params = params or {}
            if method == "doc.get":
                return {"value": json.loads(json.dumps(doc_store["value"])), "version": doc_store["version"]}
            if method == "doc.set":
                self.assertEqual(params.get("version"), doc_store["version"])
                doc_store["value"] = json.loads(json.dumps(params["value"]))
                doc_store["version"] = int(doc_store["version"]) + 1
                return {"version": doc_store["version"]}
            raise AssertionError(f"unexpected rpc: {method}")

        def fake_hc(args: list[str], *, timeout: float | None = 30.0, parse_json: bool = True):
            if args[:1] == ["run"]:
                term_seq[0] += 1
                return {"address": f"t{term_seq[0]}"}
            if args[:1] == ["ls"]:
                return {
                    "terminals": [
                        {"address": f"t{i}", "status": {"state": "idle"}, "labels": {}}
                        for i in range(1, term_seq[0] + 1)
                    ]
                }
            if args[:1] == ["kill"]:
                killed.append(args[1])
                return ""
            return {}

        no_window = HerdrError("herdr-app not running: no window socket", returncode=1)
        with (
            mock.patch.object(backend, "_app", side_effect=no_window),
            mock.patch.object(backend, "_hc_rpc", side_effect=fake_rpc),
            mock.patch.object(backend, "_hc", side_effect=fake_hc),
        ):
            ws1 = backend.workspace_create("factory-hq", cwd="/tmp/hq", focus=True)
            ws2 = backend.workspace_create("lane-1", cwd="/tmp/lane1", focus=False)
            self.assertEqual(len(backend.workspace_list()), 2)

            moved = backend.workspace_move(ws2["workspace_id"], insert_index=0)
            self.assertTrue(moved)
            self.assertEqual([w["label"] for w in backend.workspace_list()], ["lane-1", "factory-hq"])

            split_r = backend.pane_split(ws1["pane_id"], direction="right", cwd="/tmp/hq")
            split_d = backend.pane_split(split_r["pane_id"], direction="down", cwd="/tmp/hq")
            panes = backend.pane_list(ws1["workspace_id"])
            self.assertEqual(len(panes), 3)

            focus_res = backend.workspace_focus(ws1["workspace_id"])
            self.assertTrue(focus_res.get("headless"))

            backend.pane_close(split_d["pane_id"])
            self.assertEqual(len(backend.pane_list(ws1["workspace_id"])), 2)
            self.assertIn(split_d["terminal_id"], killed)

            backend.workspace_close(ws2["workspace_id"])
            self.assertEqual([w["label"] for w in backend.workspace_list()], ["factory-hq"])

    def test_notification_bridge_active_with_headless_hc(self) -> None:
        app_home = Path(self._tmp.name) / "herdr-app"
        mod_file = app_home / "mods" / "spaces-plus" / "main.js"
        mod_file.parent.mkdir(parents=True, exist_ok=True)
        mod_file.write_text("// mod", encoding="utf-8")
        backend = HerdrAppBackend(metadata_path=app_home / "workspace-metadata" / "spaces.json")
        with (
            mock.patch.object(herdr_backends, "_probe_herdr_app", return_value=False),
            mock.patch.object(herdr_backends, "_probe_hc", return_value=True),
        ):
            self.assertTrue(backend._is_herdr_app_notification_bridge_active())


class TestFleetCoordination(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def test_fleet_config_save_load_and_env_override(self) -> None:
        cfg_path = self.tmp_path / "fleet.json"
        saved = save_fleet_config(
            FleetConfig(
                role="master",
                host_name="archlinux",
                machines=("asus-nix",),
                allow_machines=("asus-nix",),
                poll_timeout_s=12.0,
            ),
            config_path=cfg_path,
        )
        self.assertEqual(saved, cfg_path)
        loaded = load_fleet_config(config_path=cfg_path, env={})
        self.assertEqual(loaded.role, "master")
        self.assertEqual(loaded.host_name, "archlinux")
        self.assertEqual(loaded.machines, ("asus-nix",))

        overridden = load_fleet_config(
            config_path=cfg_path,
            env={"FACTORY_FLEET_ROLE": "worker", "FACTORY_MASTER": "archlinux"},
        )
        self.assertTrue(overridden.is_worker())
        self.assertEqual(overridden.master, "archlinux")

    def test_discover_hc_machines_filters_temp_and_allowlist(self) -> None:
        fake_ls = {
            "machines": [
                {"name": "asus-nix", "state": "connected", "target": "linroot@100.64.0.13:2222", "temporary": False},
                {"name": "sandbox-1", "state": "connected", "target": "tmp", "temporary": True},
                {"name": "other-box", "state": "unreachable", "target": "other", "temporary": False},
            ]
        }
        cfg = FleetConfig(role="master", allow_machines=("asus-nix",), machines=("asus-nix",))
        found = discover_hc_machines(cfg=cfg, run_fn=lambda _argv, _t: fake_ls)
        self.assertEqual([m.name for m in found], ["asus-nix"])
        self.assertTrue(found[0].connected)

    def test_snapshot_roundtrip_and_merge(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "worker.db")
        now = time.time()
        ledger.create_lane(
            lane_id="dotfiles-abc",
            issue_id="dotfiles-abc",
            repo_root="/home/linroot/dotfiles",
            repo_name="dotfiles",
            worktree_path="/tmp/wt",
            branch="task/abc",
            base_branch="main",
            base_sha="deadbeef",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-low",
            workspace_id="sp1",
            orch_pane="p1",
            brain_pane="p1",
            build_pane="p2",
            pi_run_id=None,
        )
        ledger.update_lane("dotfiles-abc", stage="implement", status="NEEDS_CEO", blocker_summary="needs choice")
        ledger.open_alert("Need human", body="Approve", sound="request", lane_id="dotfiles-abc")
        raw = build_local_snapshot(
            ledger,
            cfg=FleetConfig(role="worker", host_name="asus-nix", master="archlinux"),
            agent_statuses={"p1": "idle", "p2": "blocked"},
            pending_ceo_packets=[{"event": "BLOCKED", "lane_id": "dotfiles-abc", "stage": "implement"}],
            include_beads=False,
            now=now,
        )
        raw["beads_snapshot"] = {
            "repos_scanned": 1,
            "repos_with_beads": 1,
            "repo_paths": ["/home/linroot/dotfiles"],
            "status_counts": {"open": 1},
            "errors": {},
            "issues": [
                {
                    "id": "dotfiles-xyz",
                    "title": "Remote task",
                    "status": "open",
                    "priority": 1,
                    "repo": "dotfiles",
                    "repo_path": "/home/linroot/dotfiles",
                }
            ],
        }
        remote = deserialize_remote_snapshot("asus-nix", raw)
        self.assertTrue(remote.ok)
        self.assertEqual(remote.lanes[0].lane_id, "asus-nix:dotfiles-abc")
        self.assertEqual(remote.lanes[0].machine, "asus-nix")
        self.assertEqual(remote.open_alerts[0].title, "[asus-nix] Need human")
        self.assertEqual(remote.agent_statuses["asus-nix:p2"], "blocked")
        self.assertEqual(remote.pending_ceo_packets[0]["machine"], "asus-nix")

        local_beads = {
            "repos_scanned": 1,
            "repos_with_beads": 1,
            "repo_paths": ["/home/linroot/dotfiles"],
            "status_counts": {"open": 1},
            "errors": {},
            "issues": [BeadIssue(id="dotfiles-1", title="Local", status="open", priority=2, repo="dotfiles", repo_path="/home/linroot/dotfiles")],
        }
        merged = merge_beads_snapshots(local_beads, [remote])
        self.assertEqual(merged["repos_scanned"], 2)
        self.assertEqual(len(merged["issues"]), 2)
        self.assertIn("asus-nix/dotfiles", [i.repo for i in merged["issues"]])

    def test_collect_fleet_snapshots_handles_offline_machine(self) -> None:
        machines = [
            FleetMachine(name="asus-nix", state="unreachable", why="host asleep"),
            FleetMachine(name="box-2", state="connected"),
        ]
        cfg = FleetConfig(role="master")
        snaps = collect_fleet_snapshots(
            cfg,
            machines_override=machines,
            fetch_fn=lambda m, _argv, _t: {"host": m, "role": "worker", "lanes": [], "releases": [], "open_alerts": [], "recent_events": []},
        )
        by_name = {s.machine: s for s in snaps}
        self.assertFalse(by_name["asus-nix"].ok)
        self.assertEqual(by_name["asus-nix"].error, "host asleep")
        self.assertTrue(by_name["box-2"].ok)

        text = format_fleet_status_text("archlinux", "master", [], [], snaps)
        self.assertIn("archlinux", text)
        self.assertIn("asus-nix", text)
        self.assertIn("box-2", text)

    def test_relay_ceo_packet_to_master(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], _timeout: float | None):
            calls.append(argv)
            if argv[1] == "ls":
                return {
                    "terminals": [
                        {"address": "t1", "name": "shell", "labels": {}},
                        {"address": "archlinux/t32", "name": "ceo", "labels": {"factory.agent": "ceo"}},
                    ]
                }
            return {"ok": True}

        ok, target = relay_ceo_packet_to_master(
            "archlinux",
            {"event": "BLOCKED", "lane_id": "repo-1"},
            host_name="asus-nix",
            run_fn=fake_run,
        )
        self.assertTrue(ok)
        self.assertEqual(target, "archlinux/t32")
        self.assertEqual(calls[1][:3], ["hc", "send", "--json"])
        self.assertEqual(calls[1][3], "archlinux/t32")
        self.assertIn('"machine": "asus-nix"', calls[1][4])

    def test_worker_up_and_ceo_relay_and_master_poll(self) -> None:
        worker_ledger = FactoryLedger(db_path=self.tmp_path / "w.db")
        worker_cfg = FleetConfig(role="worker", host_name="asus-nix", master="archlinux")
        worker_ctl = FactoryController(
            ledger=worker_ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=True,
            fleet_config=worker_cfg,
        )
        res = worker_ctl.up(hq_cwd=self.tmp_path / "w_hq")
        self.assertEqual(res["action"], "worker_started")
        self.assertEqual(res["role"], "worker")
        self.assertEqual(res["master"], "archlinux")

        worker_ledger.create_lane(
            lane_id="repo-1",
            issue_id="repo-1",
            repo_root=str(self.tmp_path),
            repo_name="repo",
            worktree_path=str(self.tmp_path),
            branch="task/1",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-low",
            workspace_id="w1",
            orch_pane="w1:p1",
            brain_pane="w1:p1",
            build_pane="w1:p2",
            pi_run_id=None,
        )
        lane = worker_ledger.update_lane("repo-1", stage="implement", status="NEEDS_CEO")
        worker_ctl.dry_run = False
        worker_ctl.herdr.dry_run = False
        with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(True, "archlinux/t32")) as relay_mock:
            woke = worker_ctl._wake_ceo(lane, "blk:1", {"event": "BLOCKED", "lane_id": "repo-1"})
        self.assertTrue(woke)
        relay_mock.assert_called_once()

        dry_worker_ctl = FactoryController(
            ledger=worker_ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=True,
            fleet_config=worker_cfg,
        )
        with (
            mock.patch("lib.controller.relay_ceo_packet_to_master") as dry_relay_mock,
            mock.patch.object(dry_worker_ctl.herdr, "agent_prompt") as dry_prompt_mock,
        ):
            dry_woke = dry_worker_ctl._wake_ceo(lane, "blk:dry-2", {"event": "BLOCKED", "lane_id": "repo-1"})
        self.assertTrue(dry_woke)
        dry_relay_mock.assert_not_called()
        dry_prompt_mock.assert_called_once()

        master_ledger = FactoryLedger(db_path=self.tmp_path / "m.db")
        master_herdr = HerdrClient(dry_run=True)
        master_ctl = FactoryController(
            ledger=master_ledger,
            herdr=master_herdr,
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="archlinux"),
        )
        remote_snap = deserialize_remote_snapshot(
            "asus-nix",
            {
                "host": "asus-nix",
                "role": "worker",
                "lanes": [],
                "releases": [],
                "open_alerts": [],
                "recent_events": [],
                "pending_ceo_packets": [{"event": "BLOCKED", "lane_id": "repo-1", "stage": "implement"}],
            },
        )
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[remote_snap]),
            mock.patch.object(master_herdr, "agent_prompt") as prompt_mock,
        ):
            master_ctl._poll_fleet_master(force=True)
            master_ctl._poll_fleet_master(force=True)
        prompt_mock.assert_called_once()
        self.assertEqual(prompt_mock.call_args.args[0], "ceo")
        self.assertIn('"machine": "asus-nix"', prompt_mock.call_args.args[1])

    def test_dashboard_renders_fleet_strip(self) -> None:
        frame = dashboard.render_dashboard(
            width=100,
            height=30,
            lanes=[],
            releases=[],
            progress={},
            beads_snapshot={"issues": [], "status_counts": {}, "errors": {}},
            stats_report=None,
            events=[],
            fleet_hosts=[
                {"machine": "asus-nix", "ok": True, "state": "connected", "active_lanes": 2, "open_alerts": 0, "blocked_lanes": 0},
                {"machine": "laptop-2", "ok": False, "state": "unreachable", "active_lanes": 0, "open_alerts": 0, "blocked_lanes": 0},
            ],
        )
        rendered = "\n".join(dashboard.line_text(ln) for ln in frame.lines)
        self.assertIn("FLEET", rendered)
        self.assertIn("asus-nix:2L", rendered)
        self.assertIn("laptop-2(unreachable)", rendered)

    def test_factory_ctl_remote_flag_extraction_and_fleet_cli(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        machine, rest = ctl_mod._extract_remote_machine(["--on", "asus-nix", "status", "--json"])
        self.assertEqual(machine, "asus-nix")
        self.assertEqual(rest, ["status", "--json"])

        machine2, rest2 = ctl_mod._extract_remote_machine(["--dry-run", "--on=asus-nix", "spawn", "dotfiles", "i-1"])
        self.assertEqual(machine2, "asus-nix")
        self.assertEqual(rest2, ["--dry-run", "spawn", "dotfiles", "i-1"])

        exec_argv = build_remote_exec_argv("asus-nix", ["status", "--json"])
        self.assertEqual(exec_argv[:4], ["hc", "exec", "--on", "asus-nix"])
        self.assertIn("FACTORY_REMOTE_EXEC=1", exec_argv)
        self.assertEqual(exec_argv[-3:], ["_", "status", "--json"])
        self.assertIn("exec factory-ctl", exec_argv[-4])

        cfg_path = self.tmp_path / "cli-fleet.json"
        rc = ctl_mod.main(["fleet", "init", "--role", "master", "--host-name", "archlinux", "--config", str(cfg_path)])
        self.assertEqual(rc, 0)
        self.assertTrue(cfg_path.is_file())


class TestProactiveAndMeshFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def test_proactive_config_save_load_pause_and_quiet_hours(self) -> None:
        cfg_path = self.tmp_path / "proactive.json"
        save_proactive_config(
            ProactiveConfig(
                enabled=True,
                paused=False,
                mode="propose_and_labeled",
                auto_spawn_label="auto-factory",
                allow_repos=("dotfiles",),
                max_auto_lanes=2,
                quiet_hours=(23, 7),
            ),
            config_path=cfg_path,
        )
        loaded = load_proactive_config(config_path=cfg_path, env={})
        self.assertTrue(loaded.enabled)
        self.assertFalse(loaded.paused)
        self.assertEqual(loaded.mode, "propose_and_labeled")
        self.assertEqual(loaded.quiet_hours, (23, 7))
        self.assertTrue(is_in_quiet_hours((23, 7), now_hour=1))
        self.assertFalse(is_in_quiet_hours((23, 7), now_hour=14))

        env_paused = load_proactive_config(config_path=cfg_path, env={"FACTORY_PROACTIVE_PAUSED": "1"})
        self.assertTrue(env_paused.paused)

    def test_evaluate_proactive_tick_propose_and_labeled_mode(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            paused=False,
            mode="propose_and_labeled",
            auto_spawn_label="auto-factory",
            max_auto_lanes=2,
            max_proposals_per_tick=2,
        )
        candidates = [
            ProactiveCandidate(
                issue_id="dotfiles-1",
                title="Auto task",
                priority=1,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                labels=("auto-factory",),
            ),
            ProactiveCandidate(
                issue_id="dotfiles-2",
                title="Propose task",
                priority=1,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                labels=(),
            ),
            ProactiveCandidate(
                issue_id="dotfiles-3",
                title="Low prio task",
                priority=4,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                labels=(),
            ),
        ]
        plan = evaluate_proactive_tick(cfg, candidates=candidates, lanes=[])
        self.assertFalse(plan.skipped)
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["dotfiles-1"])
        self.assertEqual([c.issue_id for c in plan.proposals], ["dotfiles-2"])

        paused_plan = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, paused=True),
            candidates=candidates,
            lanes=[],
        )
        self.assertTrue(paused_plan.skipped)
        self.assertEqual(paused_plan.skip_reason, "paused")

        propose_only = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose"),
            candidates=candidates,
            lanes=[],
        )
        self.assertEqual(propose_only.spawn_actions, ())
        self.assertEqual([c.issue_id for c in propose_only.proposals], ["dotfiles-1", "dotfiles-2"])

    def test_execute_proactive_plan_spawns_and_deduplicates(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "proactive.db")
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=2)
        c1 = ProactiveCandidate(
            issue_id="dotfiles-a",
            title="Auto labeled",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            labels=("auto-factory",),
        )
        c2 = ProactiveCandidate(
            issue_id="dotfiles-b",
            title="Needs human review",
            priority=2,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            labels=(),
        )
        plan = evaluate_proactive_tick(cfg, candidates=[c1, c2], lanes=[])
        spawned_calls: list[tuple[str, str]] = []
        notified: list[str] = []
        res = execute_proactive_plan(
            plan,
            ledger=ledger,
            spawn_local_fn=lambda rp, iid: (spawned_calls.append((rp, iid)) or {"lane_id": iid}),
            notify_agent_fn=lambda msg: (notified.append(msg) or True),
        )
        self.assertEqual(spawned_calls, [("/home/linroot/dotfiles", "dotfiles-a")])
        self.assertEqual(len(notified), 1)
        self.assertIn("PROACTIVE_DIGEST", notified[0])
        self.assertEqual(len(res["spawned"]), 1)
        self.assertEqual(len(res["proposed"]), 1)

        # Second evaluation within cooldown skips already-spawned and already-proposed items.
        plan2 = evaluate_proactive_tick(
            cfg,
            candidates=[c1, c2],
            lanes=[],
            recent_events=ledger.list_events(),
        )
        self.assertEqual(plan2.spawn_actions, ())
        self.assertEqual(plan2.proposals, ())

    def test_controller_up_proactive_and_localhost_standalone(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "standalone.db")
        ctl = FactoryController(
            ledger=ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=True,
            fleet_config=FleetConfig(role="standalone", host_name="localhost-box"),
            proactive_config=ProactiveConfig(enabled=True, mode="propose_and_labeled"),
        )
        res = ctl.up(hq_cwd=self.tmp_path / "hq")
        self.assertEqual(res["action"], "started")
        self.assertIn("proactive", res)
        self.assertEqual(res["proactive"]["action"], "started")

    def test_list_fleet_agents_cross_node_and_local_only(self) -> None:
        fake_ls = {
            "terminals": [
                {"address": "t1", "name": "ceo", "labels": {"factory.agent": "ceo", "factory.kind": "agy", "herdr.space": "sp1"}, "status": {"state": "idle"}, "cwd": "/home/linroot"},
                {"address": "t2", "name": "shell", "labels": {}, "status": None, "cwd": "/tmp"},
                {"address": "archlinux/t7", "name": "build-1", "labels": {"factory.agent": "build-1", "factory.kind": "agy", "herdr.space": "sp9"}, "status": {"state": "working"}, "cwd": "/home/linroot/dotfiles"},
            ]
        }
        agents = list_fleet_agents(run_fn=lambda _argv, _t: fake_ls)
        self.assertEqual([a["address"] for a in agents], ["t1", "archlinux/t7"])
        self.assertEqual(agents[0]["machine"], "local")
        self.assertEqual(agents[1]["machine"], "archlinux")
        text = format_fleet_agents_text(agents)
        self.assertIn("archlinux/t7", text)
        self.assertIn("build-1", text)
        self.assertIn("Agents: 1 working · 2 online · 2 hosts (factory 1/2, personal 0/0)", text)

        local_only = list_fleet_agents(local_only=True, run_fn=lambda _argv, _t: fake_ls)
        self.assertEqual([a["address"] for a in local_only], ["t1"])

    def test_list_fleet_agents_filters_finished_classifies_origin_and_falls_back(self) -> None:
        fake_ls = {
            "terminals": [
                {"address": "t1", "name": "build-demo-1", "state": "live", "labels": {"factory.agent": "build-demo-1", "factory.kind": "agy"}, "status": {"state": "blocked", "kind": "permission"}, "cwd": "/tmp/demo", "parent": "t0"},
                {"address": "t2", "name": "claude-dev", "state": "live", "agent": "claude", "labels": {}, "status": {"state": "working"}, "where": "dotfiles / 1", "cwd": "/home/linroot/dotfiles"},
                {"address": "t3", "name": "dead-agent", "state": "finished", "agent": "agy", "labels": {}, "status": {"state": "done"}, "cwd": "/tmp"},
                {"address": "t4", "name": "exited-agent", "state": "exited", "agent": "codex", "labels": {}, "status": {"state": "idle"}, "cwd": "/tmp"},
            ]
        }
        agents = list_fleet_agents(run_fn=lambda _argv, _t: fake_ls)
        self.assertEqual([a["address"] for a in agents], ["t1", "t2"])
        by_addr = {a["address"]: a for a in agents}
        self.assertEqual(by_addr["t1"]["origin"], "factory")
        self.assertEqual(by_addr["t1"]["status_kind"], "permission")
        self.assertEqual(by_addr["t1"]["parent"], "t0")
        self.assertEqual(by_addr["t2"]["origin"], "personal")

        lane = LaneRecord(
            lane_id="demo-1",
            issue_id="d1",
            repo_root="/tmp/demo",
            repo_name="demo",
            worktree_path="/tmp/wt-d1",
            branch="factory/demo-1",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=2,
            builder_model="agy",
            workspace_id="sp1",
            orch_pane=None,
            brain_pane=None,
            build_pane="t1",
            pi_run_id=None,
            stage="implement",
            status="RUNNING",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            last_ceo_wake_at=None,
            ceo_wake_retries=0,
            ceo_wake_pending=0,
            blocker_summary=None,
            created_at=1.0,
            updated_at=2.0,
            completed_at=None,
        )
        enriched = enrich_fleet_agents(agents, [lane])
        self.assertEqual(enriched[0]["lane_id"], "demo-1")
        self.assertEqual(enriched[0]["repo_name"], "demo")
        self.assertEqual(enriched[0]["stage"], "implement")
        self.assertEqual(enriched[1]["lane_id"], "")

        summary = summarize_fleet_agents(enriched)
        self.assertEqual(summary["online"], 2)
        self.assertEqual(summary["working"], 1)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["permission"], 1)
        self.assertEqual(summary["factory"], 1)
        self.assertEqual(summary["personal"], 1)
        self.assertEqual(summary["personal_working"], 1)
        self.assertEqual(summary["hosts_online"], 1)
        self.assertIn("1 blocked", format_agent_summary_line(summary))

        self.assertEqual(format_fleet_agents_text([]), "(no live agents found)")
        filtered_empty = format_fleet_agents_text([], summary=summary)
        self.assertIn("Agents: 1 working · 2 online", filtered_empty)
        self.assertIn("(no matching agents)", filtered_empty)

        def _raise(_argv: list[str], _t: float | None) -> dict:
            raise OSError("hc missing")

        fb = list_fleet_agents(
            run_fn=_raise,
            local_fallback_fn=lambda: [
                {"pane_id": "p9", "name": "agy", "agent_kind": "agy", "agent_status": "working", "workspace": "dotfiles", "cwd": "/home/linroot/dotfiles"}
            ],
        )
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0]["machine"], "local")
        self.assertEqual(fb[0]["address"], "p9")
        self.assertEqual(fb[0]["status"], "working")

    def test_cli_agents_and_fleet_agents_and_status_summary(self) -> None:
        import io
        from contextlib import redirect_stdout
        ctl_mod = _load_factory_ctl_module()
        fake_agents = [
            {"address": "t1", "local_address": "t1", "machine": "local", "pane_id": "t1", "name": "ceo", "role": "ceo", "kind": "agy", "status": "idle", "status_kind": "", "origin": "factory", "space": "factory-hq", "cwd": "/home/linroot", "parent": ""},
            {"address": "archlinux/t7", "local_address": "t7", "machine": "archlinux", "pane_id": "t7", "name": "build-1", "role": "build-1", "kind": "agy", "status": "working", "status_kind": "", "origin": "factory", "space": "sp9", "cwd": "/home/linroot/dotfiles", "parent": ""},
            {"address": "t2", "local_address": "t2", "machine": "local", "pane_id": "t2", "name": "claude", "role": "", "kind": "claude", "status": "working", "status_kind": "", "origin": "personal", "space": "notes", "cwd": "/home/linroot/notes", "parent": ""},
        ]
        db_path = self.tmp_path / "agents-cli.db"
        with mock.patch.object(ctl_mod, "list_fleet_agents", return_value=fake_agents):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl_mod.main(["--db", str(db_path), "agents", "--working", "--origin", "factory", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["summary"]["online"], 3)
            self.assertEqual(payload["summary"]["working"], 2)
            self.assertEqual([a["address"] for a in payload["agents"]], ["archlinux/t7"])

            buf_fl = io.StringIO()
            with redirect_stdout(buf_fl):
                rc = ctl_mod.main(["fleet", "agents", "--json"])
            self.assertEqual(rc, 0)
            fl_payload = json.loads(buf_fl.getvalue())
            self.assertEqual(fl_payload["summary"]["online"], 3)
            self.assertEqual(fl_payload["summary"]["hosts_online"], 2)

            buf_st = io.StringIO()
            with redirect_stdout(buf_st):
                rc = ctl_mod.main(["--db", str(db_path), "status", "--local", "--json"])
            self.assertEqual(rc, 0)
            st_payload = json.loads(buf_st.getvalue())
            self.assertEqual(st_payload["agent_summary"]["working"], 2)
            self.assertEqual(len(st_payload["agents"]), 3)

    def test_load_cached_fleet_snapshots_and_master_agents_enrichment(self) -> None:
        now = time.time()
        cache_path = self.tmp_path / "fleet-cache.json"
        core_path = self.tmp_path / "fleet-cache.core.json"
        lane_payload = {
            "lane_id": "dotfiles-xyz",
            "issue_id": "dotfiles-xyz",
            "repo_root": "/home/linroot/dotfiles",
            "repo_name": "dotfiles",
            "worktree_path": "/tmp/wt",
            "branch": "factory/dotfiles-xyz",
            "base_branch": "main",
            "base_sha": "abc",
            "stage": "implement",
            "status": "ACTIVE",
            "orch_pane": "t1",
            "brain_pane": "t2",
            "build_pane": "t7",
            "workspace_id": "sp9",
        }
        cache_doc = {
            "version": 1,
            "machines": {
                "archlinux": {
                    "payload": {"version": 1, "host": "archlinux", "role": "worker", "ts": now, "lanes": [lane_payload]},
                    "section_ts": {"core": now},
                    "updated_at": now,
                },
                "asus-nix": {
                    "payload": {"version": 1, "host": "asus-nix", "role": "worker", "ts": now - 600.0, "lanes": []},
                    "section_ts": {"core": now - 600.0},
                    "updated_at": now - 600.0,
                },
            },
        }
        cache_path.write_text(json.dumps(cache_doc), encoding="utf-8")

        fallback_snaps = load_cached_fleet_snapshots(FleetConfig(role="master"), cache_path=cache_path)
        self.assertEqual([s.machine for s in fallback_snaps], ["archlinux", "asus-nix"])
        self.assertEqual(all(s.ok and s.state == "cached" for s in fallback_snaps), True)

        core_doc = {
            "version": 1,
            "machines": {
                "archlinux": cache_doc["machines"]["archlinux"],
                "asus-nix": cache_doc["machines"]["asus-nix"],
            },
        }
        core_path.write_text(json.dumps(core_doc), encoding="utf-8")
        allowed_snaps = load_cached_fleet_snapshots(
            FleetConfig(role="master", allow_machines=("archlinux",)),
            cache_path=cache_path,
        )
        self.assertEqual([s.machine for s in allowed_snaps], ["archlinux"])

        explicit_snaps = load_cached_fleet_snapshots(
            FleetConfig(role="master", auto_discover_hc=False, machines=("asus-nix",)),
            cache_path=cache_path,
        )
        self.assertEqual([s.machine for s in explicit_snaps], ["asus-nix"])

        self.assertEqual(
            load_cached_fleet_snapshots(
                FleetConfig(role="master", auto_discover_hc=False, machines=()),
                cache_path=cache_path,
            ),
            [],
        )

        fresh_snaps = load_cached_fleet_snapshots(
            FleetConfig(role="master"),
            cache_path=cache_path,
            max_age_s=60.0,
        )
        self.assertEqual([s.machine for s in fresh_snaps], ["archlinux"])

        ctl_mod = _load_factory_ctl_module()
        db_path = self.tmp_path / "master-agents.db"
        fleet_cfg_path = self.tmp_path / "master-fleet.json"
        fleet_cfg_path.write_text(
            json.dumps({"role": "master", "host_name": "bay-claw", "auto_discover_hc": True}),
            encoding="utf-8",
        )
        fake_agents = [
            {
                "address": "archlinux/t7",
                "local_address": "t7",
                "machine": "archlinux",
                "pane_id": "t7",
                "name": "build-1",
                "role": "build-1",
                "kind": "agy",
                "status": "working",
                "status_kind": "",
                "origin": "personal",
                "space": "sp9",
                "cwd": "/home/linroot/dotfiles",
                "parent": "",
            }
        ]
        with (
            mock.patch.dict(
                os.environ,
                {"FACTORY_FLEET_CACHE": str(cache_path), "FACTORY_FLEET_CONFIG": str(fleet_cfg_path)},
                clear=False,
            ),
            mock.patch.object(ctl_mod, "list_fleet_agents", return_value=fake_agents),
            mock.patch.object(ctl_mod, "load_fleet_config", return_value=FleetConfig(role="master", host_name="bay-claw")),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ctl_mod.main(["--db", str(db_path), "agents", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload["agents"]), 1)
        ag = payload["agents"][0]
        self.assertEqual(ag["lane_id"], "archlinux:dotfiles-xyz")
        self.assertEqual(ag["issue_id"], "dotfiles-xyz")
        self.assertEqual(ag["repo_name"], "dotfiles")
        self.assertEqual(ag["stage"], "implement")
        self.assertEqual(ag["lane_status"], "ACTIVE")

    def test_list_fleet_agents_and_cli_dry_run_skip_hc(self) -> None:
        run_spy = mock.Mock(side_effect=AssertionError("hc must not run in dry-run"))
        self.assertEqual(list_fleet_agents(dry_run=True, run_fn=run_spy), [])
        run_spy.assert_not_called()

        ctl_mod = _load_factory_ctl_module()
        db_path = self.tmp_path / "dry-agents.db"
        with mock.patch.object(fleet, "run_cli", side_effect=AssertionError("run_cli must not run in dry-run")):
            for argv in (
                ["--dry-run", "--db", str(db_path), "agents", "--json"],
                ["--dry-run", "fleet", "agents", "--json"],
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = ctl_mod.main(argv)
                self.assertEqual(rc, 0, msg=f"Failed argv={argv}")
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["agents"], [])

    def test_proactive_cli_init_pause_resume_and_spawn_new_flag(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        cfg_path = self.tmp_path / "proactive-cli.json"
        self.assertEqual(
            ctl_mod.main(["proactive", "init", "--mode", "propose_and_labeled", "--label", "auto-factory", "--config", str(cfg_path)]),
            0,
        )
        self.assertEqual(ctl_mod.main(["proactive", "pause", "--config", str(cfg_path)]), 0)
        self.assertTrue(load_proactive_config(config_path=cfg_path, env={}).paused)
        self.assertEqual(ctl_mod.main(["proactive", "resume", "--config", str(cfg_path)]), 0)
        self.assertFalse(load_proactive_config(config_path=cfg_path, env={}).paused)

        parser = ctl_mod.build_parser()
        parsed = parser.parse_args(["spawn", "--repo", "/tmp/repo", "--new", "Add endpoint", "--priority", "1", "--label", "auto-factory"])
        self.assertEqual(parsed.new, "Add endpoint")
        self.assertEqual(parsed.priority, 1)
        self.assertEqual(parsed.label, ["auto-factory"])

    def test_hq_and_proactive_settings_auto_permissions_and_hard_denies(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "perms.db")
        hq_dir = (self.tmp_path / "hq-perms").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        ctl = FactoryController(
            ledger=ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=True,
            prompts_dir=Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory" / "prompts",
        )
        ceo_cfg = json.loads(ctl._write_ceo_settings(hq_dir).read_text(encoding="utf-8"))
        pro_cfg = json.loads(ctl._write_proactive_settings(hq_dir).read_text(encoding="utf-8"))

        for name, cfg in (("ceo", ceo_cfg), ("proactive", pro_cfg)):
            self.assertNotIn("sandbox", cfg, f"{name} must omit sandbox key")
            self.assertEqual(cfg.get("agentMode"), "auto", f"{name} must set agentMode=auto")
            self.assertEqual(cfg.get("toolPermission"), "proceed-in-sandbox", f"{name} must set toolPermission=proceed-in-sandbox")
            self.assertIn(str(hq_dir), cfg.get("trustedWorkspaces", []), f"{name} missing trustedWorkspaces")
            self.assertTrue(cfg.get("allowNonWorkspaceAccess"))
            allow = cfg["permissions"]["allow"]
            deny = cfg["permissions"]["deny"]
            for expected_allow in (
                "command(factory-ctl --on)",
                "command(factory-ctl beads-watch)",
                "command(factory-ctl advise)",
                "command(factory-ctl release)",
                "command(factory-ctl decide)",
                "command(herdr space list)",
                "command(hc file read)",
                "command(git fetch)",
                "command(git pull --ff-only)",
                "command(jq)",
                "command(rg)",
            ):
                self.assertIn(expected_allow, allow, f"{name} missing allow rule {expected_allow}")
            self.assertTrue(
                any(r.startswith("command(regex:^bd(") and "--repo" in r for r in allow),
                f"{name} missing --cwd/--repo bd allow regex",
            )
            self.assertTrue(
                any("kubectl --context" in r and "get|" in r for r in allow),
                f"{name} missing read-only kubectl allow regex",
            )
            self.assertNotIn("command(git pull)", allow, f"{name} must not allow bare git pull")
            self.assertTrue(
                any(r.startswith("command(regex:") and "ls-files" in r and "--no-pager" in r for r in allow),
                f"{name} missing flag-aware git allow regex",
            )
            self.assertTrue(
                any(r.startswith("command(regex:") and "commit|push|reset|checkout|rebase|merge" in r for r in deny),
                f"{name} missing flag-aware git hard-deny regex",
            )
            for expected_deny in (
                "write_file(*)",
                "command(ssh)",
                "command(scp)",
                "command(rsync)",
                "command(sudo)",
                "command(python3)",
                "command(python)",
                "command(git push)",
            ):
                self.assertIn(expected_deny, deny, f"{name} missing deny rule {expected_deny}")

        pro_settings_path = ctl._write_proactive_settings(hq_dir)
        with mock.patch.object(ctl.herdr, "agent_start") as start_mock, mock.patch.object(ctl.herdr, "agent_prompt"):
            with mock.patch.dict(os.environ, {"FACTORY_PROACTIVE_KIND": "agy"}):
                ctl._launch_proactive_in_pane("pane-pro", pro_settings_path)
            agy_kwargs = start_mock.call_args.kwargs
            self.assertEqual(agy_kwargs["kind"], "agy")
            self.assertIn("--mode", agy_kwargs["args"])
            self.assertIn("auto", agy_kwargs["args"])
            self.assertNotIn("accept-edits", agy_kwargs["args"])
            self.assertIn("--sandbox", agy_kwargs["args"])
            self.assertIn("--settings", agy_kwargs["args"])

            start_mock.reset_mock()
            with mock.patch.dict(os.environ, {"FACTORY_PROACTIVE_KIND": "claude"}):
                ctl._launch_proactive_in_pane("pane-pro", pro_settings_path)
            self.assertEqual(start_mock.call_args.kwargs["kind"], "claude")
            self.assertIsNone(start_mock.call_args.kwargs["args"])

        pane_cfg = json.loads(
            ctl._write_lane_settings(hq_dir, repo_name="dotfiles", repo_root=str(hq_dir)).read_text(encoding="utf-8")
        )
        perms_json = json.loads(
            (Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory" / "permissions.json").read_text(
                encoding="utf-8"
            )
        )
        from lib.controller import GIT_CEO_ALLOW_RULES, GIT_LANE_ALLOW_RULES

        for rule in GIT_CEO_ALLOW_RULES:
            self.assertIn(rule, perms_json["ceo"]["allow"])
        for rule in GIT_LANE_ALLOW_RULES:
            self.assertIn(rule, perms_json["lane"]["allow"])

        import re

        for name, cfg in (("proactive", pro_cfg), ("ceo", ceo_cfg), ("lane", pane_cfg)):
            allow = cfg["permissions"]["allow"]
            self.assertIn("command(git grep)", allow, f"{name} missing command(git grep)")
            git_regexes = [
                re.compile(r[len("command(regex:") : -1])
                for r in allow
                if r.startswith("command(regex:^git") and "|grep" in r
            ]
            self.assertTrue(git_regexes, f"{name} missing git grep flag-aware regex")
            for cmd in (
                "git -C /repo grep pattern",
                "git -C/repo grep -n pattern",
                'git -C "/path with space" grep foo',
                "git --no-pager -C /repo grep -i bar",
            ):
                self.assertTrue(any(rx.match(cmd) for rx in git_regexes), f"{name} rejected {cmd!r}")
            for bad_cmd in (
                "git -C /repo grep foo; rm -rf /",
                "git -C /repo grep foo | cat",
            ):
                self.assertFalse(any(rx.match(bad_cmd) for rx in git_regexes), f"{name} allowed {bad_cmd!r}")

    def test_deserialize_remote_snapshot_with_progress_and_blocked_lanes(self) -> None:
        from lib.progress import ProgressSnapshot

        ledger = FactoryLedger(db_path=self.tmp_path / "prog-worker.db")
        now = time.time()
        ledger.create_lane(
            lane_id="ansible-bfrp",
            issue_id="ansible-bfrp",
            repo_root="/home/linroot/ansible",
            repo_name="ansible",
            worktree_path=str(self.tmp_path / "wt-bfrp"),
            branch="factory/ansible-bfrp",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="sp-lane",
            orch_pane=None,
            brain_pane="p1",
            build_pane="p2",
            pi_run_id=None,
        )
        ledger.update_lane("ansible-bfrp", stage="deliver", status="BLOCKED_LANE", blocker_summary="PR CI failed")
        raw = build_local_snapshot(
            ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
            now=now,
        )
        raw["progress"] = {
            "ansible-bfrp": ProgressSnapshot(
                source="file",
                kind="ansible",
                updated_at=now - 5.0,
                heartbeat_ttl_s=300.0,
                phase="soak",
                current_target="node-1",
                completed=2,
                total=5,
                detail="waiting soak",
                status="running",
            ).to_dict(now=now)
        }
        snap = deserialize_remote_snapshot("archlinux", raw)
        self.assertTrue(snap.ok)
        self.assertEqual(snap.summary_dict()["blocked_lanes"], 1)
        prog = snap.progress["archlinux:ansible-bfrp"]
        self.assertEqual(prog.completed, 2)
        self.assertEqual(prog.total, 5)
        self.assertEqual(prog.current_target, "node-1")
        self.assertEqual(prog.phase, "soak")

    def test_master_render_board_and_sidebar_badges_include_fleet_lanes(self) -> None:
        from lib.progress import ProgressSnapshot

        worker_ledger = FactoryLedger(db_path=self.tmp_path / "arch-worker.db")
        now = time.time()
        worker_ledger.create_lane(
            lane_id="ansible-bfrp",
            issue_id="ansible-bfrp",
            repo_root="/home/linroot/ansible",
            repo_name="ansible",
            worktree_path=str(self.tmp_path / "wt-active"),
            branch="factory/ansible-bfrp",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="sp-lane",
            orch_pane=None,
            brain_pane="p1",
            build_pane="p2",
            pi_run_id=None,
        )
        worker_ledger.update_lane("ansible-bfrp", stage="deliver", status="RUN")
        worker_ledger.create_lane(
            lane_id="kube-8gdo",
            issue_id="kube-8gdo",
            repo_root="/home/linroot/kube-lvl47",
            repo_name="kube-lvl47",
            worktree_path=str(self.tmp_path / "wt-done"),
            branch="factory/kube-8gdo",
            base_branch="main",
            base_sha="def456",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="sp-done",
            orch_pane=None,
            brain_pane="p3",
            build_pane="p4",
            pi_run_id=None,
        )
        worker_ledger.update_lane(
            "kube-8gdo",
            stage="done",
            status="CLEANED",
            first_pass_accept=1,
            completed_at=now - 60.0,
        )

        raw = build_local_snapshot(
            worker_ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
            now=now,
        )
        raw["progress"] = {
            "ansible-bfrp": ProgressSnapshot(
                source="file",
                kind="ansible",
                updated_at=now - 10.0,
                phase="verify",
                current_target="host-a",
                completed=3,
                total=4,
                status="running",
            ).to_dict(now=now)
        }
        remote_snap = deserialize_remote_snapshot("archlinux", raw)

        master_ledger = FactoryLedger(db_path=self.tmp_path / "bay-master.db")
        master_ledger.open_alert("Proactive Triage: ansible-dj5", body="P1 ready", source="proactive")
        reported: dict[str, dict[str, str]] = {}

        class _FakeHerdr(HerdrClient):
            def __init__(self, ws_label: str) -> None:
                super().__init__(dry_run=True)
                self._ws_label = ws_label

            def is_inside_herdr(self) -> bool:
                return True

            def workspace_list(self) -> list[dict]:
                return [{"workspace_id": "sp-hq", "label": self._ws_label, "name": self._ws_label}]

            def agent_list(self) -> list[dict]:
                return []

            def workspace_report_metadata(self, workspace_id: str, *, source: str = "factory-ctl", tokens=None, clear_tokens=None, ttl_ms=None) -> dict:
                reported[workspace_id] = dict(tokens or {})
                return {"supported": True}

        master_ctl = FactoryController(
            ledger=master_ledger,
            herdr=_FakeHerdr("factory-hq"),
            dry_run=True,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
        )
        master_ctl._fleet_snapshots = [remote_snap]

        board = master_ctl.render_board(width=140)
        self.assertIn("(1/4 active)", board)
        self.assertIn("done=1/2 (50%)", board)
        self.assertIn("Fleet: ●archlinux:1L", board)
        self.assertIn("archlinux:ansible-bfrp", board)
        self.assertIn("3/4 host-a:verify", board)

        master_ctl._publish_sidebar_stats()
        self.assertEqual(reported.get("sp-hq", {}).get("factory_alert"), "▲1 ATTN 1/4act 1✓")

        reported.clear()
        worker_ctl = FactoryController(
            ledger=worker_ledger,
            herdr=_FakeHerdr("factory-worker"),
            dry_run=True,
            fleet_config=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
        )
        worker_ctl._publish_sidebar_stats()
        self.assertIn("1/4act 1✓", reported.get("sp-hq", {}).get("factory_stats", ""))

    def test_hq_tui_hooks_wire_fleet_and_status_polls_master(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()
        args = parser.parse_args(["stats", "--watch"])
        with mock.patch.object(ctl_mod, "load_fleet_config", return_value=FleetConfig(role="master", host_name="bay-claw")):
            hooks = ctl_mod._make_hq_tui_hooks(args)
        self.assertIsNotNone(hooks["collect_beads_fn"])
        self.assertIsNotNone(hooks["fleet_snapshots_fn"])
        self.assertIsNotNone(hooks["remote_release_action_fn"])
        self.assertIsNotNone(hooks["agent_statuses_fn"])

    def test_remote_snapshot_propagates_auto_factory_labels_to_master_proactive(self) -> None:
        worker_ledger = FactoryLedger(db_path=Path(self._tmp.name) / "worker-lbl.db")
        kube_path = Path("/home/linroot/code/kube-lvl47")
        issue = BeadIssue(
            id="kube-ren1",
            title="[renovate] nevalions/kube-lvl47#720: cryptography patch",
            status="open",
            priority=2,
            repo="kube-lvl47",
            repo_path=str(kube_path),
        )
        fake_local_beads = {
            "repos_scanned": 1,
            "repos_with_beads": 1,
            "repo_paths": [str(kube_path)],
            "status_counts": {"open": 1},
            "errors": {},
            "issues": [issue],
        }
        with mock.patch.object(fleet, "collect_local_beads", return_value=fake_local_beads):
            raw_snap = build_local_snapshot(
                worker_ledger,
                cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
                include_beads=True,
                beads_repos=[kube_path],
                labeled_reader=lambda rpath, lbl: [issue] if lbl == "auto-factory" else [],
            )
        remote_snap = deserialize_remote_snapshot("archlinux", raw_snap)
        cands = proactive.gather_proactive_candidates(
            {"repo_paths": [], "issues": []},
            [remote_snap],
            auto_spawn_label="auto-factory",
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].machine, "archlinux")
        self.assertEqual(cands[0].labels, ("auto-factory",))
        plan = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("kube-lvl47",), max_auto_lanes=2),
            candidates=cands,
            lanes=[],
        )
        self.assertEqual(len(plan.spawn_actions), 1)
        self.assertEqual(plan.spawn_actions[0].issue_id, "kube-ren1")
        self.assertEqual(plan.spawn_actions[0].machine, "archlinux")


class TestMultiHostDedupeAndDoltSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "FACTORY_BEADS_SYNC_STATE_DIR": str(self.tmp_path / "sync-state"),
                "FACTORY_BEADS_LOCK_DIR": str(self.tmp_path / "bd-locks"),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_merge_beads_snapshots_dedupes_by_canonical_repo_and_freshness(self) -> None:
        local_snap = {
            "repos_scanned": 1,
            "repos_with_beads": 1,
            "repo_paths": ["/home/linroot/ansible"],
            "issues": [
                BeadIssue(
                    id="ans-1",
                    title="Downgraded issue",
                    status="open",
                    priority=3,
                    updated_at="2026-12-06T12:00:00Z",
                    repo="ansible",
                    repo_path="/home/linroot/ansible",
                    machine="",
                ),
                BeadIssue(
                    id="ans-2",
                    title="In progress locally",
                    status="in_progress",
                    priority=2,
                    updated_at="2026-12-06T10:00:00Z",
                    repo="ansible",
                    repo_path="/home/linroot/ansible",
                    machine="",
                ),
                BeadIssue(
                    id="ans-4",
                    title="Reopened locally",
                    status="open",
                    priority=2,
                    updated_at="2026-12-06T14:00:00Z",
                    repo="ansible",
                    repo_path="/home/linroot/ansible",
                    machine="",
                ),
            ],
            "closed_issues": {
                "ansible:ans-3": "2026-12-06T13:00:00Z",
            },
            "status_counts": {"open": 2, "in_progress": 1},
            "errors": {},
        }
        remote_snap = deserialize_remote_snapshot(
            "asus-nix",
            {
                "role": "worker",
                "host": "asus-nix",
                "beads_snapshot": {
                    "repos_scanned": 1,
                    "repos_with_beads": 1,
                    "repo_paths": ["/home/linroot/ansible"],
                    "issues": [
                        {
                            "id": "ans-1",
                            "title": "Stale P1 copy",
                            "status": "open",
                            "priority": 1,
                            "updated_at": "2026-12-05T12:00:00Z",
                            "repo": "ansible",
                            "repo_path": "/home/linroot/ansible",
                        },
                        {
                            "id": "ans-2",
                            "title": "Stale open copy",
                            "status": "open",
                            "priority": 2,
                            "updated_at": "2026-12-06T10:00:00Z",
                            "repo": "ansible",
                            "repo_path": "/home/linroot/ansible",
                        },
                        {
                            "id": "ans-3",
                            "title": "Stale open closed elsewhere",
                            "status": "open",
                            "priority": 1,
                            "updated_at": "2026-12-06T11:00:00Z",
                            "repo": "ansible",
                            "repo_path": "/home/linroot/ansible",
                        },
                        {
                            "id": "ans-5",
                            "title": "Unique remote issue",
                            "status": "open",
                            "priority": 2,
                            "updated_at": "2026-12-06T11:00:00Z",
                            "repo": "ansible",
                            "repo_path": "/home/linroot/ansible",
                        },
                    ],
                    "closed_issues": {
                        "ansible:ans-4": "2026-12-06T12:00:00Z",
                    },
                    "status_counts": {"open": 4},
                    "errors": {},
                },
            },
        )

        merged = merge_beads_snapshots(local_snap, [remote_snap])
        by_id = {i.id: i for i in merged["issues"]}
        self.assertEqual(set(by_id.keys()), {"ans-1", "ans-2", "ans-4", "ans-5"})
        self.assertEqual(by_id["ans-1"].priority, 3)
        self.assertEqual(by_id["ans-2"].status, "in_progress")
        self.assertEqual(merged["repos_with_beads"], 1)
        self.assertEqual(merged["status_counts"], {"open": 3, "in_progress": 1})

    def test_proactive_dedupe_cooldown_labels_and_epic_filtering(self) -> None:
        self.assertEqual(canonical_repo_name("asus-nix/kube-lvl47", machine="asus-nix"), "kube-lvl47")
        self.assertEqual(canonical_dedupe_key("asus-nix:asus-nix/kube-lvl47:kl-1"), "kube-lvl47:kl-1")
        self.assertEqual(canonical_dedupe_key("archlinux:kube-lvl47:kl-1"), "kube-lvl47:kl-1")

        self.assertTrue(is_epic_issue(issue_type="epic", title="Normal title"))
        self.assertTrue(is_epic_issue(title="[epic] Umbrella work"))
        self.assertTrue(is_epic_issue(title="  [EPIC] Umbrella work"))
        self.assertTrue(is_epic_issue(title="[umbrella] Track rollout"))
        self.assertTrue(is_epic_issue(title="Epic: Big migration"))
        self.assertTrue(is_epic_issue(labels=("umbrella",)))
        self.assertFalse(is_epic_issue(issue_type="task", title="Fix epic fail in parser"))

        local_beads = {
            "repo_paths": ["/home/linroot/kube-lvl47"],
            "issues": [
                BeadIssue(
                    id="kl-1",
                    title="Auto-labeled task",
                    status="open",
                    priority=1,
                    updated_at="2026-12-06T10:00:00Z",
                    repo="kube-lvl47",
                    repo_path="/home/linroot/kube-lvl47",
                ),
                BeadIssue(
                    id="kl-epic",
                    title="[epic] Should be skipped",
                    status="open",
                    priority=1,
                    issue_type="epic",
                    updated_at="2026-12-06T10:00:00Z",
                    repo="kube-lvl47",
                    repo_path="/home/linroot/kube-lvl47",
                ),
            ],
            "closed_issues": {"kube-lvl47:kl-closed": "2026-12-06T12:00:00Z"},
        }
        remote_snap = RemoteHostSnapshot(
            machine="asus-nix",
            state="connected",
            ok=True,
            beads_snapshot={
                "issues": [
                    BeadIssue(
                        id="kl-1",
                        title="Auto-labeled task",
                        status="open",
                        priority=1,
                        updated_at="2026-12-06T11:00:00Z",
                        repo="asus-nix/kube-lvl47",
                        repo_path="asus-nix:/home/linroot/kube-lvl47",
                        machine="asus-nix",
                    ),
                    BeadIssue(
                        id="kl-closed",
                        title="Stale open on remote",
                        status="open",
                        priority=1,
                        updated_at="2026-12-06T10:00:00Z",
                        repo="asus-nix/kube-lvl47",
                        repo_path="asus-nix:/home/linroot/kube-lvl47",
                        machine="asus-nix",
                    ),
                ],
                "closed_issues": {},
            },
        )
        cands = gather_proactive_candidates(
            local_beads,
            [remote_snap],
            labeled_reader=lambda _rp, lbl: [
                BeadIssue(id="kl-1", title="Auto-labeled task", status="open", priority=1)
            ]
            if lbl == "auto-factory"
            else [],
        )
        self.assertEqual([c.issue_id for c in cands], ["kl-1", "kl-epic"])
        self.assertEqual(cands[0].dedupe_key(), "kube-lvl47:kl-1")
        self.assertIn("auto-factory", cands[0].labels)

        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("kube-lvl47",))
        plan = evaluate_proactive_tick(cfg, candidates=cands, lanes=[])
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["kl-1"])
        self.assertEqual(plan.proposals, ())

        stale_vs_in_progress = dedupe_proactive_candidates(
            [
                ProactiveCandidate(
                    issue_id="kl-2",
                    title="Stale open",
                    priority=1,
                    status="open",
                    repo="asus-nix/kube-lvl47",
                    repo_path="asus-nix:/home/linroot/kube-lvl47",
                    machine="asus-nix",
                    updated_at="2026-12-06T09:00:00Z",
                ),
                ProactiveCandidate(
                    issue_id="kl-2",
                    title="In progress",
                    priority=1,
                    status="in_progress",
                    repo="kube-lvl47",
                    repo_path="/home/linroot/kube-lvl47",
                    updated_at="2026-12-06T09:00:00Z",
                ),
            ]
        )
        plan2 = evaluate_proactive_tick(cfg, candidates=stale_vs_in_progress, lanes=[])
        self.assertEqual(plan2.spawn_actions, ())
        self.assertEqual(plan2.proposals, ())

    def test_dolt_remotes_and_sync_local_repo_dolt(self) -> None:
        class _Proc:
            def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        repo_dir = self.tmp_path / "dotfiles"
        repo_dir.mkdir()

        def _no_remote_runner(cmd, **_kwargs):
            self.assertEqual(cmd, ["bd", "dolt", "remote", "list", "--json"])
            return _Proc(0, "[]\nNOTE: bd --json output format will change in v2.0\n")

        remotes, err = list_dolt_remotes(repo_dir, run_fn=_no_remote_runner)
        self.assertIsNone(err)
        self.assertEqual(remotes, [])

        skip_res = sync_local_repo_dolt(repo_dir, run_fn=_no_remote_runner)
        self.assertTrue(skip_res["ok"])
        self.assertEqual(skip_res["status"], "skipped_no_remote")

        calls: list[list[str]] = []

        def _sync_runner(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(0, '[{"name": "origin", "url": "https://forgejo.example/dolt"}]')
            return _Proc(0, "")

        dry_res = sync_local_repo_dolt(repo_dir, dry_run=True, strategy="ours", run_fn=_sync_runner)
        self.assertTrue(dry_res["ok"])
        self.assertEqual(dry_res["status"], "would_sync")
        self.assertEqual(len(calls), 1)

        calls.clear()
        live_res = sync_local_repo_dolt(repo_dir, dry_run=False, strategy="theirs", run_fn=_sync_runner)
        self.assertTrue(live_res["ok"])
        self.assertEqual(live_res["status"], "synced")
        self.assertEqual(
            calls,
            [
                ["bd", "dolt", "remote", "list", "--json"],
                ["bd", "dolt", "pull", "--strategy", "theirs"],
                ["bd", "dolt", "push", "--no-adopt"],
                ["bd", "--readonly", "vc", "status", "--json"],
            ],
        )
        for cmd in calls:
            self.assertNotIn("--force", cmd)
            self.assertNotIn("--yes", cmd)

        calls.clear()

        def _pull_fail_runner(cmd, **_kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(0, '[{"name": "origin", "url": "https://forgejo.example/dolt"}]')
            if cmd[:3] == ["bd", "dolt", "pull"]:
                return _Proc(1, "", "merge conflict")
            return _Proc(0, "")

        fail_res = sync_local_repo_dolt(repo_dir, run_fn=_pull_fail_runner)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["status"], "error")
        self.assertEqual(len(calls), 2)

    def test_probe_remote_dolt_ref_and_sync_local_repo_dolt_bootstrap(self) -> None:
        class _Proc:
            def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        repo_flat = self.tmp_path / "portfolio"
        (repo_flat / ".beads").mkdir(parents=True)
        (repo_flat / ".beads" / "metadata.json").write_text('{"dolt_mode":"embedded","dolt_database":"portfolio"}', encoding="utf-8")
        (repo_flat / ".beads" / "config.yaml").write_text(
            'sync.remote: "git+ssh://git@git.butakov.su:2222/nevalions/portfolio.git" # primary\n',
            encoding="utf-8",
        )
        seen_cmds: list[list[str]] = []

        def _ls_present(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            return _Proc(0, "abc123def456\trefs/dolt/data\n")

        probe = probe_remote_dolt_ref(repo_flat, run_fn=_ls_present)
        self.assertTrue(probe["ok"])
        self.assertTrue(probe["has_dolt_ref"])
        self.assertEqual(probe["remote"], "ssh://git@git.butakov.su:2222/nevalions/portfolio.git")
        self.assertEqual(probe["ref_sha"], "abc123def456")
        self.assertEqual(seen_cmds, [["git", "ls-remote", "ssh://git@git.butakov.su:2222/nevalions/portfolio.git", "refs/dolt/data"]])

        repo_nested = self.tmp_path / "thinker"
        (repo_nested / ".beads").mkdir(parents=True)
        (repo_nested / ".beads" / "metadata.json").write_text('{"dolt_mode":"embedded","dolt_database":"thinker"}', encoding="utf-8")
        (repo_nested / ".beads" / "config.yaml").write_text(
            "sync:\n  remote: 'git+https://git.butakov.su/nevalions/thinker.git'\n",
            encoding="utf-8",
        )
        seen_cmds.clear()
        probe_nested = probe_remote_dolt_ref(repo_nested, run_fn=lambda cmd, **_kw: (seen_cmds.append(list(cmd)) or _Proc(0, "")))
        self.assertTrue(probe_nested["ok"])
        self.assertFalse(probe_nested["has_dolt_ref"])
        self.assertEqual(probe_nested["remote"], "https://git.butakov.su/nevalions/thinker.git")

        repo_fallback = self.tmp_path / "jarvis"
        (repo_fallback / ".beads").mkdir(parents=True)
        (repo_fallback / ".beads" / "metadata.json").write_text('{"dolt_mode":"embedded","dolt_database":"jarvis"}', encoding="utf-8")
        probe_fail = probe_remote_dolt_ref(repo_fallback, run_fn=lambda _cmd, **_kw: _Proc(128, "", "fatal: could not read"))
        self.assertFalse(probe_fail["ok"])
        self.assertEqual(probe_fail["remote"], "origin")
        self.assertIn("could not read", probe_fail["error"])

        no_boot_calls: list[list[str]] = []

        def _missing_db_runner(cmd, **_kwargs):
            no_boot_calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(1, "", "Error: no beads database found")
            return _Proc(0, "")

        hint_res = sync_local_repo_dolt(repo_flat, bootstrap=False, run_fn=_missing_db_runner)
        self.assertFalse(hint_res["ok"])
        self.assertEqual(hint_res["status"], "error")
        self.assertTrue(hint_res["missing_local_db"])
        self.assertIn("--bootstrap", hint_res["hint"])
        self.assertEqual(no_boot_calls, [["bd", "dolt", "remote", "list", "--json"]])

        skip_calls: list[list[str]] = []

        def _no_ref_runner(cmd, **_kwargs):
            skip_calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(1, "", "Error: no beads database found")
            if cmd[:2] == ["git", "ls-remote"]:
                return _Proc(0, "")
            raise AssertionError(f"unexpected write command: {cmd}")

        skip_res = sync_local_repo_dolt(repo_flat, bootstrap=True, dry_run=False, run_fn=_no_ref_runner)
        self.assertTrue(skip_res["ok"])
        self.assertEqual(skip_res["status"], "skipped_no_remote_dolt_ref")
        self.assertEqual(
            skip_calls,
            [
                ["bd", "dolt", "remote", "list", "--json"],
                ["git", "ls-remote", "ssh://git@git.butakov.su:2222/nevalions/portfolio.git", "refs/dolt/data"],
            ],
        )

        dry_calls: list[list[str]] = []

        def _has_ref_dry_runner(cmd, **_kwargs):
            dry_calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(1, "", "Error: no beads database found")
            if cmd[:2] == ["git", "ls-remote"]:
                return _Proc(0, "deadbeef\trefs/dolt/data\n")
            raise AssertionError(f"unexpected command during dry-run: {cmd}")

        (repo_flat / ".beads").chmod(0o755)
        dry_res = sync_local_repo_dolt(repo_flat, bootstrap=True, dry_run=True, run_fn=_has_ref_dry_runner)
        self.assertTrue(dry_res["ok"])
        self.assertEqual(dry_res["status"], "would_bootstrap")
        self.assertEqual(dry_res["remote_dolt_ref"], "deadbeef")
        self.assertEqual([a["action"] for a in dry_res["actions"]], ["probe_remote_dolt_ref", "bootstrap", "pull", "push"])
        self.assertEqual((repo_flat / ".beads").stat().st_mode & 0o777, 0o755)

        live_calls: list[list[str]] = []
        remote_listed_count = 0

        def _has_ref_live_runner(cmd, **_kwargs):
            nonlocal remote_listed_count
            live_calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                remote_listed_count += 1
                if remote_listed_count == 1:
                    return _Proc(1, "", "Error: no beads database found")
                return _Proc(0, '[{"name": "origin", "url": "git+ssh://git@git.butakov.su:2222/nevalions/portfolio.git"}]')
            if cmd[:2] == ["git", "ls-remote"]:
                return _Proc(0, "deadbeef\trefs/dolt/data\n")
            return _Proc(0, "")

        live_res = sync_local_repo_dolt(repo_flat, bootstrap=True, dry_run=False, run_fn=_has_ref_live_runner)
        self.assertTrue(live_res["ok"])
        self.assertEqual(live_res["status"], "bootstrapped")
        self.assertTrue(live_res["bootstrapped"])
        self.assertEqual((repo_flat / ".beads").stat().st_mode & 0o777, 0o700)
        self.assertTrue(any(a.get("action") == "chmod_0700" for a in live_res["actions"]))
        self.assertEqual(
            live_calls,
            [
                ["bd", "dolt", "remote", "list", "--json"],
                ["git", "ls-remote", "ssh://git@git.butakov.su:2222/nevalions/portfolio.git", "refs/dolt/data"],
                ["bd", "bootstrap", "--yes"],
                ["bd", "dolt", "remote", "list", "--json"],
                ["bd", "dolt", "pull"],
                ["bd", "dolt", "push", "--no-adopt"],
                ["bd", "--readonly", "vc", "status", "--json"],
            ],
        )
        for cmd in live_calls:
            self.assertNotEqual(cmd[:2], ["bd", "init"])
            self.assertNotIn("--force", cmd)

        repo_incomplete = self.tmp_path / "incomplete"
        (repo_incomplete / ".beads" / "embeddeddolt" / "incomplete" / ".dolt").mkdir(parents=True)
        (repo_incomplete / ".beads" / "metadata.json").write_text(
            '{"dolt_mode":"embedded","dolt_database":"incomplete"}',
            encoding="utf-8",
        )
        inc_calls: list[list[str]] = []
        inc_res = sync_local_repo_dolt(
            repo_incomplete,
            bootstrap=True,
            run_fn=lambda cmd, **_kw: (inc_calls.append(list(cmd)) or _Proc(1, "", "Error: no beads database found")),
        )
        self.assertFalse(inc_res["ok"])
        self.assertEqual(inc_res["status"], "error")
        self.assertTrue(inc_res["incomplete_active"])
        self.assertIn("bead doctor", inc_res["hint"])
        self.assertEqual(inc_calls, [["bd", "dolt", "remote", "list", "--json"]])

    def test_sync_fleet_beads_bootstrap_forwarding_summary_text_and_cli(self) -> None:
        recorded_local: list[dict[str, object]] = []
        recorded_remote: list[tuple[str, dict[str, object]]] = []

        report = sync_fleet_beads(
            FleetConfig(role="master", host_name="bay-claw"),
            local_repos=[self.tmp_path / "portfolio"],
            bootstrap=True,
            machines_override=[FleetMachine(name="archlinux", state="connected")],
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **kw: (
                recorded_local.append(dict(kw))
                or {
                    "ok": True,
                    "synced": 0,
                    "bootstrapped": 1,
                    "would_bootstrap": 0,
                    "skipped_no_remote": 0,
                    "skipped_no_remote_dolt_ref": 0,
                    "failed": 0,
                    "repos": [{"repo": "portfolio", "status": "bootstrapped"}],
                }
            ),
            remote_sync_fn=lambda m, **kw: (
                recorded_remote.append((m, dict(kw)))
                or {
                    "host": "archlinux.local",
                    "hosts": {
                        "archlinux.local": {
                            "ok": True,
                            "synced": 0,
                            "bootstrapped": 0,
                            "would_bootstrap": 0,
                            "skipped_no_remote": 0,
                            "skipped_no_remote_dolt_ref": 1,
                            "failed": 0,
                            "repos": [
                                {
                                    "repo": "thinker",
                                    "status": "skipped_no_remote_dolt_ref",
                                    "note": "no refs/dolt/data",
                                }
                            ],
                        }
                    },
                    "summary": {
                        "ok": True,
                        "synced_repos": 0,
                        "bootstrapped_repos": 0,
                        "would_bootstrap_repos": 0,
                        "skipped_no_remote": 0,
                        "skipped_no_remote_dolt_ref": 1,
                        "failed_repos": 0,
                    },
                }
            ),
        )
        self.assertTrue(report["bootstrap"])
        self.assertTrue(report["summary"]["ok"])
        self.assertEqual(report["summary"]["bootstrapped_repos"], 1)
        self.assertEqual(report["summary"]["skipped_no_remote_dolt_ref"], 1)
        self.assertTrue(recorded_local[0].get("bootstrap"))
        self.assertTrue(recorded_local[1].get("bootstrap"))
        self.assertTrue(recorded_remote[0][1].get("bootstrap"))

        no_ref_local_calls: list[dict[str, object]] = []
        no_ref_remote_calls: list[tuple[str, dict[str, object]]] = []

        def _fake_local_no_ref(_r: object, **kw: object) -> dict[str, object]:
            no_ref_local_calls.append(dict(kw))
            if not kw.get("bootstrap"):
                return {
                    "ok": False,
                    "synced": 0,
                    "bootstrapped": 0,
                    "would_bootstrap": 0,
                    "skipped_no_remote": 0,
                    "skipped_no_remote_dolt_ref": 0,
                    "failed": 1,
                    "repos": [{"repo": "portfolio", "status": "error", "error": "Error: no beads database found"}],
                }
            return {
                "ok": True,
                "synced": 0,
                "bootstrapped": 0,
                "would_bootstrap": 0,
                "skipped_no_remote": 0,
                "skipped_no_remote_dolt_ref": 1,
                "failed": 0,
                "repos": [{"repo": "portfolio", "status": "skipped_no_remote_dolt_ref", "note": "no refs/dolt/data"}],
            }

        def _fake_remote_no_ref(m: str, **kw: object) -> dict[str, object]:
            no_ref_remote_calls.append((m, dict(kw)))
            if not kw.get("bootstrap"):
                return {
                    "host": m,
                    "hosts": {
                        m: {
                            "ok": False,
                            "synced": 0,
                            "bootstrapped": 0,
                            "would_bootstrap": 0,
                            "skipped_no_remote": 0,
                            "skipped_no_remote_dolt_ref": 0,
                            "failed": 1,
                            "repos": [{"repo": "thinker", "status": "error", "error": "Error: no beads database found"}],
                        }
                    },
                    "summary": {"ok": False, "failed_repos": 1},
                }
            return {
                "host": m,
                "hosts": {
                    m: {
                        "ok": True,
                        "synced": 0,
                        "bootstrapped": 0,
                        "would_bootstrap": 0,
                        "skipped_no_remote": 0,
                        "skipped_no_remote_dolt_ref": 1,
                        "failed": 0,
                        "repos": [{"repo": "thinker", "status": "skipped_no_remote_dolt_ref", "note": "no refs/dolt/data"}],
                    }
                },
                "summary": {"ok": True, "skipped_no_remote_dolt_ref": 1, "failed_repos": 0},
            }

        multi_report = sync_fleet_beads(
            FleetConfig(role="master", host_name="bay-claw"),
            local_repos=[self.tmp_path / "portfolio"],
            bootstrap=True,
            machines_override=[
                FleetMachine(name="archlinux", state="connected"),
                FleetMachine(name="asus-nix", state="connected"),
            ],
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=_fake_local_no_ref,
            remote_sync_fn=_fake_remote_no_ref,
        )
        self.assertTrue(multi_report["summary"]["ok"])
        self.assertEqual(multi_report["summary"]["failed_repos"], 0)
        self.assertEqual(multi_report["summary"]["skipped_no_remote_dolt_ref"], 3)
        self.assertTrue(no_ref_local_calls[0].get("bootstrap"))
        self.assertTrue(no_ref_local_calls[1].get("bootstrap"))
        self.assertEqual(len(no_ref_remote_calls), 3)
        self.assertTrue(all(call_kw.get("bootstrap") for _m, call_kw in no_ref_remote_calls))
        self.assertEqual(multi_report["hosts"]["bay-claw"]["converge_pull"]["skipped_no_remote_dolt_ref"], 1)
        self.assertEqual(multi_report["hosts"]["archlinux"]["converge_pull"]["skipped_no_remote_dolt_ref"], 1)

        rendered = format_fleet_sync_beads_text(report)
        self.assertIn("bootstrapped=1", rendered)
        self.assertIn("no_dolt_ref=1", rendered)
        self.assertIn("bay-claw:portfolio: bootstrapped", rendered)
        self.assertIn("archlinux:thinker: skipped_no_remote_dolt_ref (no refs/dolt/data)", rendered)

        warn_first_text = format_fleet_sync_beads_text(
            {
                "dry_run": True,
                "host": "archlinux",
                "role": "worker",
                "summary": {"ok": False, "failed_repos": 1},
                "hosts": {
                    "archlinux": {
                        "ok": False,
                        "failed": 1,
                        "repos": [
                            {
                                "repo": "cluster-agent",
                                "status": "error",
                                "error": "Warning: .beads has permissions 0755\nError: no beads database found\nHint: run bd bootstrap",
                            }
                        ],
                    }
                },
            }
        )
        self.assertIn("archlinux:cluster-agent: error (Error: no beads database found)", warn_first_text)

        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()
        bad_args = parser.parse_args(["fleet", "sync-beads", "--bootstrap", "--push-only"])
        with mock.patch.object(ctl_mod, "load_fleet_config", return_value=FleetConfig(role="standalone", host_name="laptop")):
            with self.assertRaisesRegex(ValueError, "--bootstrap cannot be combined with --push-only"):
                ctl_mod.cmd_fleet(bad_args)

        ok_args = parser.parse_args(["fleet", "sync-beads", "--bootstrap", "--dry-run", "--local", "--json"])
        with mock.patch.object(ctl_mod, "load_fleet_config", return_value=FleetConfig(role="standalone", host_name="laptop")), mock.patch.object(
            ctl_mod,
            "sync_fleet_beads",
            return_value={
                "dry_run": True,
                "local_only": True,
                "bootstrap": True,
                "host": "laptop",
                "role": "standalone",
                "drift": {"shared_repos": 0, "drifted_repos": 0, "total_stale_open": 0, "repos": []},
                "hosts": {},
                "offline_machines": [],
                "summary": {
                    "ok": True,
                    "synced_repos": 0,
                    "bootstrapped_repos": 0,
                    "would_bootstrap_repos": 0,
                    "skipped_no_remote": 0,
                    "skipped_no_remote_dolt_ref": 0,
                    "failed_repos": 0,
                    "drifted_repos": 0,
                    "total_stale_open": 0,
                },
            },
        ) as mock_sync:
            rc = ctl_mod.cmd_fleet(ok_args)
        self.assertEqual(rc, 0)
        self.assertTrue(mock_sync.call_args.kwargs["bootstrap"])

    def test_compute_beads_drift_report_and_sync_fleet_beads(self) -> None:
        drift = compute_beads_drift_report(
            {
                "archlinux": {
                    "repo_paths": ["/home/linroot/ansible"],
                    "issues": [
                        BeadIssue(id="ans-2", title="Open", status="open", priority=1, updated_at="2026-12-06T12:00:00Z", repo="ansible", repo_path="/home/linroot/ansible"),
                    ],
                    "closed_issues": {"ansible:ans-1": "2026-12-06T12:00:00Z"},
                },
                "asus-nix": {
                    "repo_paths": ["asus-nix:/home/linroot/ansible"],
                    "issues": [
                        BeadIssue(id="ans-1", title="Stale open", status="open", priority=1, updated_at="2026-12-05T12:00:00Z", repo="asus-nix/ansible", repo_path="asus-nix:/home/linroot/ansible", machine="asus-nix"),
                        BeadIssue(id="ans-2", title="Stale prio", status="open", priority=2, updated_at="2026-12-06T11:00:00Z", repo="asus-nix/ansible", repo_path="asus-nix:/home/linroot/ansible", machine="asus-nix"),
                    ],
                    "closed_issues": {},
                },
            }
        )
        self.assertEqual(drift["shared_repos"], 1)
        self.assertEqual(drift["drifted_repos"], 1)
        self.assertEqual(drift["total_stale_open"], 1)
        asus_stats = drift["repos"][0]["hosts"]["asus-nix"]
        self.assertEqual(asus_stats["stale_open_count"], 1)
        self.assertEqual(asus_stats["stale_metadata_count"], 1)
        self.assertEqual(asus_stats["sample_stale_ids"], ["ans-1", "ans-2"])

        sync_calls: list[tuple[str, bool, bool, bool]] = []
        report = sync_fleet_beads(
            FleetConfig(role="master", host_name="bay-claw"),
            local_repos=[self.tmp_path / "ansible"],
            machines_override=[
                FleetMachine(name="archlinux", state="connected"),
                FleetMachine(name="asus-nix", state="offline", why="tailscale down"),
            ],
            local_beads_fn=lambda _r: {"repo_paths": [str(self.tmp_path / "ansible")], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": ["archlinux:/home/linroot/ansible"], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **kw: (
                sync_calls.append(("bay-claw", kw["pull"], kw["push"], kw["dry_run"]))
                or {"ok": True, "synced": 1, "skipped_no_remote": 0, "failed": 0, "repos": []}
            ),
            remote_sync_fn=lambda m, **kw: (
                sync_calls.append((m, kw["pull"], kw["push"], kw["dry_run"]))
                or {"ok": True, "synced": 1, "skipped_no_remote": 0, "failed": 0, "repos": []}
            ),
        )
        self.assertTrue(report["summary"]["ok"])
        self.assertEqual(report["offline_machines"], ["asus-nix"])
        self.assertEqual(
            sync_calls,
            [
                ("bay-claw", True, True, False),
                ("archlinux", True, True, False),
                ("bay-claw", True, False, False),
            ],
        )

        standalone = sync_fleet_beads(
            FleetConfig(role="standalone", host_name="laptop"),
            local_repos=[self.tmp_path / "ansible"],
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            local_sync_fn=lambda _r, **kw: {"ok": True, "synced": 0, "would_sync": 1, "skipped_no_remote": 0, "failed": 0, "repos": []},
            dry_run=True,
        )
        self.assertTrue(standalone["summary"]["ok"])
        self.assertTrue(standalone["dry_run"])

        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()
        args = parser.parse_args(["fleet", "sync-beads", "--dry-run", "--local", "--json"])
        with mock.patch.object(ctl_mod, "load_fleet_config", return_value=FleetConfig(role="standalone", host_name="laptop")), mock.patch.object(
            ctl_mod,
            "sync_fleet_beads",
            return_value={
                "dry_run": True,
                "local_only": True,
                "host": "laptop",
                "role": "standalone",
                "drift": {"shared_repos": 0, "drifted_repos": 0, "total_stale_open": 0, "repos": []},
                "hosts": {},
                "offline_machines": [],
                "summary": {"ok": True, "synced_repos": 0, "skipped_no_remote": 0, "failed_repos": 0, "drifted_repos": 0, "total_stale_open": 0},
            },
        ):
            rc = ctl_mod.cmd_fleet(args)
        self.assertEqual(rc, 0)

    def test_remote_sync_host_alias_mismatch_and_drift_edge_cases(self) -> None:
        drift = compute_beads_drift_report(
            {
                "archlinux": {
                    "repo_paths": ["/home/linroot/src/ansible"],
                    "remotes": {"/home/linroot/src/ansible": "https://forgejo.example/org/ansible.git"},
                    "issues": [
                        BeadIssue(
                            id="ans-reopened",
                            title="Reopened on archlinux",
                            status="open",
                            priority=1,
                            updated_at="2026-12-06T14:00:00Z",
                            repo="ansible",
                            repo_path="/home/linroot/src/ansible",
                        ),
                    ],
                    "closed_issues": {"ansible:ans-closed": "2026-12-06T13:00:00Z"},
                },
                "asus-nix": {
                    "repo_paths": ["asus-nix:/srv/ansible"],
                    "remotes": {"asus-nix:/srv/ansible": "https://forgejo.example/org/ansible"},
                    "issues": [
                        BeadIssue(
                            id="ans-closed",
                            title="Stale open on asus-nix",
                            status="open",
                            priority=1,
                            updated_at="2026-12-06T11:00:00Z",
                            repo="asus-nix/ansible",
                            repo_path="asus-nix:/srv/ansible",
                            machine="asus-nix",
                        ),
                    ],
                    "closed_issues": {"ansible:ans-reopened": "2026-12-06T12:00:00Z"},
                },
            }
        )
        self.assertEqual(drift["shared_repos"], 1)
        self.assertEqual(drift["drifted_repos"], 1)
        self.assertEqual(drift["total_stale_open"], 1)
        asus_stats = drift["repos"][0]["hosts"]["asus-nix"]
        self.assertEqual(asus_stats["stale_open_count"], 1)
        self.assertEqual(asus_stats["missing_open_count"], 1)
        self.assertEqual(asus_stats["sample_stale_ids"], ["ans-closed", "ans-reopened"])

        fail_report = sync_fleet_beads(
            FleetConfig(role="master", host_name="bay-claw"),
            local_repos=[self.tmp_path / "ansible"],
            machines_override=[FleetMachine(name="asus-nix", state="connected")],
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **_kw: {"ok": True, "synced": 1, "skipped_no_remote": 0, "failed": 0, "repos": []},
            remote_sync_fn=lambda _m, **_kw: {
                "host": "asus-nix.local",
                "hosts": {
                    "asus-nix.local": {
                        "ok": False,
                        "synced": 0,
                        "skipped_no_remote": 0,
                        "failed": 1,
                        "repos": [],
                    }
                },
                "summary": {"ok": False, "synced_repos": 0, "skipped_no_remote": 0, "failed_repos": 1},
            },
        )
        self.assertFalse(fail_report["summary"]["ok"])
        self.assertEqual(fail_report["summary"]["failed_repos"], 1)

        ok_report = sync_fleet_beads(
            FleetConfig(role="master", host_name="bay-claw"),
            local_repos=[self.tmp_path / "ansible"],
            machines_override=[FleetMachine(name="asus-nix", state="connected")],
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **_kw: {"ok": True, "synced": 1, "skipped_no_remote": 0, "failed": 0, "repos": []},
            remote_sync_fn=lambda _m, **_kw: {
                "host": "asus-nix.local",
                "hosts": {
                    "asus-nix.local": {
                        "ok": True,
                        "synced": 2,
                        "skipped_no_remote": 0,
                        "failed": 0,
                        "repos": [],
                    }
                },
                "summary": {"ok": True, "synced_repos": 2, "skipped_no_remote": 0, "failed_repos": 0},
            },
        )
        self.assertTrue(ok_report["summary"]["ok"])
        self.assertEqual(ok_report["summary"]["synced_repos"], 3)

    def test_sync_local_repo_dolt_noop_push_skip_and_failsafe_matrix(self) -> None:
        class _Proc:
            def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        repo_dir = self.tmp_path / "repo-noop"
        repo_dir.mkdir()
        state = {
            "remote": '[{"name": "origin", "url": "git+ssh://git@git.butakov.su:2222/org/repo.git"}]',
            "vc_seq": [],
            "pull_out": "Already up to date",
            "vc_rc": 0,
        }
        calls: list[list[str]] = []

        def runner(cmd, **_kw):
            calls.append(list(cmd))
            if cmd[:3] == ["bd", "dolt", "remote"]:
                return _Proc(0, state["remote"])
            if cmd[:4] == ["bd", "--readonly", "vc", "status"]:
                if state["vc_rc"] != 0:
                    return _Proc(state["vc_rc"], "", "vc failed")
                payload = state["vc_seq"].pop(0) if state["vc_seq"] else {"branch": "main", "commit": "aaa"}
                return _Proc(0, json.dumps(payload))
            if cmd[:3] == ["bd", "dolt", "pull"]:
                return _Proc(0, state["pull_out"])
            return _Proc(0, "")

        state["vc_seq"] = [{"branch": "main", "commit": "c1"}]
        r1 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["pushed"])
        self.assertFalse(r1["push_skipped_noop"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)
        self.assertFalse((repo_dir / ".beads").exists())

        calls.clear()
        state["vc_seq"] = [{"branch": "main", "commit": "c1"}, {"branch": "main", "commit": "c1"}]
        r2 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["pushed"])
        self.assertTrue(r2["push_skipped_noop"])
        self.assertNotIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["pull_out"] = "Fast-forward"
        state["vc_seq"] = [{"branch": "main", "commit": "c1"}, {"branch": "main", "commit": "c2"}]
        r3 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["pushed"])
        self.assertTrue(r3["push_skipped_noop"])
        self.assertNotIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["pull_out"] = "Already up to date"
        state["vc_seq"] = [{"branch": "main", "commit": "c3"}, {"branch": "main", "commit": "c3"}]
        r4 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r4["ok"])
        self.assertTrue(r4["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["vc_seq"] = [
            {"branch": "main", "commit": "c3", "uncommitted": True},
            {"branch": "main", "commit": "c3"},
        ]
        r5 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r5["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["pull_out"] = "Merged remote changes"
        state["vc_seq"] = [
            {"branch": "main", "commit": "c3"},
            {"branch": "main", "commit": "c4"},
            {"branch": "main", "commit": "c4"},
        ]
        r6 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r6["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["pull_out"] = "Already up to date"
        state["remote"] = '[{"name": "origin", "url": "git+ssh://git@git.butakov.su:2222/org/moved.git"}]'
        state["vc_seq"] = [{"branch": "main", "commit": "c5"}]
        r7 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r7["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["vc_rc"] = 1
        r8 = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r8["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["vc_rc"] = 0
        state["vc_seq"] = [{"branch": "main", "commit": "c5"}, {"branch": "main", "commit": "c5"}]
        sync_local_repo_dolt(repo_dir, run_fn=runner)
        calls.clear()
        state["vc_seq"] = [{"branch": "main", "commit": "c5"}, {"branch": "main", "commit": "c5"}]
        r9 = sync_local_repo_dolt(repo_dir, skip_noop_push=False, run_fn=runner)
        self.assertTrue(r9["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

        calls.clear()
        state["vc_seq"] = [{"branch": "main", "commit": "c5"}, {"branch": "main", "commit": "c6"}]
        r_pull = sync_local_repo_dolt(repo_dir, pull=True, push=False, run_fn=runner)
        self.assertTrue(r_pull["ok"])
        calls.clear()
        state["vc_seq"] = [{"branch": "main", "commit": "c6"}, {"branch": "main", "commit": "c6"}]
        r_skip_after_pull = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r_skip_after_pull["push_skipped_noop"])

        calls.clear()
        state["vc_seq"] = [{"branch": "main", "commit": "c6"}, {"branch": "other", "commit": "c6"}, {"branch": "other", "commit": "c6"}]
        r_branch_change = sync_local_repo_dolt(repo_dir, run_fn=runner)
        self.assertTrue(r_branch_change["pushed"])
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

    def test_sync_local_beads_repos_mux_pacing_and_pushed_repos(self) -> None:
        class _Proc:
            def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        r1 = self.tmp_path / "alpha"
        r2 = self.tmp_path / "beta"
        r3 = self.tmp_path / "noremote"
        for d in (r1, r2, r3):
            d.mkdir()

        seen_envs: list[str] = []

        def runner(cmd, cwd="", env=None, **_kw):
            name = Path(cwd).name
            if cmd[:3] == ["bd", "dolt", "remote"]:
                if name == "noremote":
                    return _Proc(0, "[]")
                return _Proc(0, f'[{{"name":"origin","url":"git+ssh://git@git.butakov.su:2222/org/{name}.git"}}]')
            if cmd[:4] == ["bd", "--readonly", "vc", "status"]:
                return _Proc(0, json.dumps({"branch": "main", "commit": f"{name}-c1"}))
            if env and "GIT_SSH_COMMAND" in env:
                seen_envs.append(env["GIT_SSH_COMMAND"])
            return _Proc(0, "")

        sleeps: list[float] = []
        with mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "1"}, clear=False):
            os.environ.pop("GIT_SSH_COMMAND", None)
            dry_out = sync_local_beads_repos([r1, r2, r3], dry_run=True, run_fn=runner, sleep_fn=sleeps.append)
        self.assertEqual(sleeps, [])
        self.assertFalse(dry_out["ssh_mux_active"])

        with mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "1"}, clear=False):
            os.environ.pop("GIT_SSH_COMMAND", None)
            res = sync_local_beads_repos([r1, r2, r3], run_fn=runner, sleep_fn=sleeps.append)
        self.assertTrue(res["ssh_mux_active"])
        self.assertEqual(res["pushed"], 2)
        self.assertEqual(res["push_skipped_noop"], 0)
        self.assertEqual(res["pushed_repos"], ["alpha", "beta"])
        self.assertEqual(sleeps, [0.4, 0.4])
        self.assertTrue(seen_envs)
        self.assertTrue(all("ControlMaster=auto" in cmd for cmd in seen_envs))

        sleeps_warm: list[float] = []
        with mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "0"}, clear=False):
            res_warm = sync_local_beads_repos([r3, r3], run_fn=runner, sleep_fn=sleeps_warm.append)
        self.assertFalse(res_warm["ssh_mux_active"])
        self.assertEqual(sleeps_warm, [])

    def test_sync_fleet_beads_targeted_converge_pull_and_legacy_fallback(self) -> None:
        cfg = FleetConfig(role="master", host_name="bay-claw")
        machines = [FleetMachine(name="archlinux", state="connected")]

        conv_calls_zero: list[tuple[str, dict[str, object]]] = []
        rep_zero = sync_fleet_beads(
            cfg,
            local_repos=[],
            machines_override=machines,
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **kw: (
                conv_calls_zero.append(("local", dict(kw)))
                or {"ok": True, "synced": 2, "pushed": 0, "push_skipped_noop": 2, "pushed_repos": [], "failed": 0, "repos": []}
            ),
            remote_sync_fn=lambda m, **kw: (
                conv_calls_zero.append((m, dict(kw)))
                or {"ok": True, "synced": 2, "pushed": 0, "push_skipped_noop": 2, "pushed_repos": [], "failed": 0, "repos": []}
            ),
            timeout_s=30.0,
        )
        self.assertEqual(len(conv_calls_zero), 2)
        self.assertEqual(conv_calls_zero[1][1]["timeout_s"], 180.0)
        self.assertEqual(rep_zero["hosts"]["bay-claw"]["converge_pull"]["reason"], "no_remote_pushes")
        self.assertEqual(rep_zero["summary"]["pushed_repos"], 0)
        self.assertEqual(rep_zero["summary"]["push_skipped_noop"], 4)

        conv_calls_subset: list[tuple[str, dict[str, object]]] = []
        rep_subset = sync_fleet_beads(
            cfg,
            local_repos=[],
            machines_override=machines,
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **kw: (
                conv_calls_subset.append(("local", dict(kw)))
                or {"ok": True, "synced": 2, "pushed": 0, "push_skipped_noop": 2, "pushed_repos": [], "failed": 0, "repos": []}
            ),
            remote_sync_fn=lambda m, **kw: (
                conv_calls_subset.append((m, dict(kw)))
                or {"ok": True, "synced": 2, "pushed": 1, "push_skipped_noop": 1, "pushed_repos": ["dotfiles"], "failed": 0, "repos": []}
            ),
            timeout_s=30.0,
        )
        self.assertEqual(len(conv_calls_subset), 3)
        self.assertEqual(list(conv_calls_subset[2][1]["repo_filter"]), ["dotfiles"])
        self.assertEqual(rep_subset["summary"]["pushed_repos"], 1)
        self.assertEqual(rep_subset["summary"]["push_skipped_noop"], 3)

        conv_calls_legacy: list[tuple[str, dict[str, object]]] = []
        sync_fleet_beads(
            cfg,
            local_repos=[],
            machines_override=machines,
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=lambda _r, **kw: (
                conv_calls_legacy.append(("local", dict(kw)))
                or {"ok": True, "synced": 2, "failed": 0, "repos": []}
            ),
            remote_sync_fn=lambda m, **kw: (
                conv_calls_legacy.append((m, dict(kw)))
                or {"ok": True, "synced": 2, "failed": 0, "repos": []}
            ),
            timeout_s=30.0,
        )
        self.assertEqual(len(conv_calls_legacy), 3)
        self.assertEqual(list(conv_calls_legacy[2][1]["repo_filter"]), [])

        seen_timeouts: list[float] = []

        def fake_remote_ctl(_machine, _argv, *, timeout_s=60.0, **_kw):
            seen_timeouts.append(timeout_s)
            return subprocess.CompletedProcess(["hc"], 0, '{"ok": true, "repos": []}', "")

        with mock.patch.object(fleet, "run_remote_factory_ctl", side_effect=fake_remote_ctl):
            fleet._run_remote_sync_beads("archlinux", timeout_s=30.0)
            fleet._run_remote_sync_beads("archlinux", timeout_s=30.0, repo_filter=["dotfiles"])
            fleet._run_remote_sync_beads("archlinux", timeout_s=30.0, remote_timeout_s=25.0)
        self.assertEqual(seen_timeouts, [180.0, 45.0, 25.0])

    def test_relay_ceo_packet_to_master_finds_labeled_ceo_without_labels_field(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], _timeout: float | None):
            calls.append(argv)
            if argv[:4] == ["hc", "ls", "--json", "--label"]:
                return {
                    "terminals": [
                        {
                            "address": "bay-claw/t7",
                            "agent": "antigravity",
                            "cwd": "/home/linroot/.local/state/factory",
                            "state": "live",
                            "status": "done",
                            "where": "factory-hq / 1",
                        }
                    ]
                }
            return {"ok": True}

        ok, target = relay_ceo_packet_to_master(
            "bay-claw",
            {"event": "BLOCKED", "lane_id": "kube-lvl47-kube-ghu7"},
            host_name="archlinux",
            run_fn=fake_run,
        )
        self.assertTrue(ok)
        self.assertEqual(target, "bay-claw/t7")
        self.assertEqual(calls[0], ["hc", "ls", "--json", "--label", "factory.agent=ceo"])
        self.assertEqual(calls[1][:4], ["hc", "send", "--json", "bay-claw/t7"])

    def test_list_fleet_agents_infers_hq_and_proactive_roles_without_labels(self) -> None:
        fake_ls = {
            "terminals": [
                {"address": "bay-claw/t7", "agent": "antigravity", "state": "live", "status": "done", "where": "factory-hq / 1", "cwd": "/home/linroot/.local/state/factory"},
                {"address": "bay-claw/t11", "agent": "antigravity", "state": "live", "status": "done", "where": "factory-proactive / 1", "cwd": "/home/linroot/.local/state/factory"},
                {"address": "bay-claw/t8", "agent": "zsh", "state": "live", "where": "factory-hq / 1", "cwd": "/home/linroot/.local/state/factory"},
            ]
        }
        agents = list_fleet_agents(run_fn=lambda _argv, _t: fake_ls)
        by_addr = {a["address"]: a for a in agents}
        self.assertIn("bay-claw/t7", by_addr)
        self.assertIn("bay-claw/t11", by_addr)
        self.assertNotIn("bay-claw/t8", by_addr)
        self.assertEqual(by_addr["bay-claw/t7"]["name"], "ceo")
        self.assertEqual(by_addr["bay-claw/t11"]["name"], "proactive")

    def test_lane_permissions_for_kube_lvl47_and_ci_images(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "lane-perms.db")
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)

        import re

        def _matches_rule(rule: str, cmd: str) -> bool:
            if rule.startswith("command(regex:") and rule.endswith(")"):
                return re.fullmatch(rule[len("command(regex:") : -1], cmd) is not None
            if rule.startswith("command(") and rule.endswith(")"):
                prefix = rule[len("command(") : -1]
                return cmd == prefix or cmd.startswith(prefix + " ")
            return False

        for repo_name, expected_cmds, expected_concrete in (
            (
                "kube-lvl47",
                [
                    "command(docker push)",
                    "command(docker build)",
                    "command(docker logs)",
                    "command(trivy)",
                    "command(yamllint)",
                    "command(kubeconform)",
                    "command(kubectl kustomize)",
                    "command(kubectl rollout status)",
                    "command(kubectl rollout history)",
                    "command(flux logs)",
                    "command(scripts/ship.sh)",
                ],
                [
                    "bash captcha/image/build.sh",
                    "python3 .forgejo/check.py",
                    "bash ./scripts/harbor-login.sh",
                    "bash forgejo-runners/init/env-setup.sh build",
                    "n8n/build.sh",
                    "bash n8n/build.sh",
                    "./n8n/build.sh",
                    "bash ./n8n/build.sh",
                ],
            ),
            (
                "ci-images",
                [
                    "command(./build.sh)",
                    "command(bash build.sh)",
                    "command(docker push)",
                    "command(docker build)",
                    "command(trivy)",
                    "command(shellcheck)",
                    "command(./init/render-repo-variables.sh)",
                ],
                [
                    "./scripts/build.sh",
                ],
            ),
        ):
            repo_dir = self.tmp_path / repo_name
            repo_dir.mkdir(parents=True, exist_ok=True)
            wt_dir = self.tmp_path / "worktrees" / f"{repo_name}-t1"
            wt_dir.mkdir(parents=True, exist_ok=True)
            settings_path = ctl._write_lane_settings(wt_dir, repo_name=repo_name, repo_root=repo_dir)
            cfg = json.loads(settings_path.read_text(encoding="utf-8"))
            allow = set(cfg["permissions"]["allow"])
            deny = set(cfg["permissions"]["deny"])
            for cmd in expected_cmds:
                self.assertIn(cmd, allow, f"missing {cmd} in {repo_name} lane settings")
            for concrete in expected_concrete:
                self.assertTrue(
                    any(_matches_rule(r, concrete) for r in allow),
                    f"expected allow regex to match {concrete!r} in {repo_name} lane settings",
                )
            self.assertIn("command(git pull --ff-only)", allow)
            self.assertIn("command(python3 -m compileall)", allow)
            self.assertIn("command(python3 -m pytest)", allow)
            self.assertIn("command(python3 -m py_compile)", allow)
            self.assertTrue(
                any(r.startswith("command(regex:") and "ls-files" in r and "--no-pager" in r for r in allow),
                f"missing flag-aware git allow regex in {repo_name} lane settings",
            )
            self.assertTrue(
                any(r.startswith("command(regex:") and "worktree +remove" in r for r in deny),
                f"missing flag-aware git hard-deny regex in {repo_name} lane settings",
            )
            for forbidden in (
                "command(kubectl apply)",
                "command(kubectl delete)",
                "command(kubectl patch)",
                "command(kubectl replace)",
                "command(kubectl edit)",
                "command(kubectl scale)",
                "command(kubectl exec)",
                "command(kubectl rollout restart)",
                "command(kubectl rollout undo)",
                "command(kubectl rollout pause)",
                "command(kubectl rollout resume)",
                "command(git push --force)",
            ):
                self.assertIn(forbidden, deny)
            self.assertNotIn("command(kubectl rollout)", deny)
            self.assertNotIn(str(repo_dir.resolve()), cfg["trustedWorkspaces"])
            self.assertIn(str(wt_dir.resolve()), cfg["trustedWorkspaces"])
            self.assertIn(str(wt_dir.parent), cfg["trustedWorkspaces"])

        proactive_path = ctl._write_proactive_settings(self.tmp_path / "hq-pro")
        pro_cfg = json.loads(proactive_path.read_text(encoding="utf-8"))
        self.assertIn("command(factory-ctl bead)", pro_cfg["permissions"]["allow"])
        self.assertIn("command(factory-ctl kube-watch)", pro_cfg["permissions"]["allow"])
        self.assertIn("command(bd close)", pro_cfg["permissions"]["allow"])
        self.assertIn("command(bd label)", pro_cfg["permissions"]["allow"])
        self.assertIn("write_file(*)", pro_cfg["permissions"]["deny"])
        self.assertIn("command(hc exec)", pro_cfg["permissions"]["deny"])
        self.assertIn("command(hc run)", pro_cfg["permissions"]["deny"])
        self.assertEqual(ProactiveConfig().model, "gemini-helium-high")

    def test_proactive_triage_verdicts_control_autospawn_and_snooze(self) -> None:
        from lib.ledger import ProactiveTriageRecord

        now = 1_800_000_000.0
        cfg = ProactiveConfig(
            enabled=True,
            paused=False,
            mode="propose_and_labeled",
            auto_spawn_label="auto-factory",
            allow_repos=(),
            max_auto_lanes=2,
            max_proposals_per_tick=3,
        )
        cands = [
            ProactiveCandidate(issue_id="b-stale", title="Already fixed", priority=1, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux", updated_at="2026-12-01T00:00:00Z"),
            ProactiveCandidate(issue_id="b-manual", title="Rotate secret", priority=1, status="open", repo="archlinux/ansible", repo_path="archlinux:/ansible", machine="archlinux", updated_at="2026-12-01T00:00:00Z"),
            ProactiveCandidate(issue_id="b-easy", title="Fix lint typo", priority=2, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux", updated_at="2026-12-02T00:00:00Z"),
            ProactiveCandidate(issue_id="b-p3", title="Untriaged P3 task", priority=3, status="open", repo="archlinux/dotfiles", repo_path="archlinux:/dotfiles", machine="archlinux", updated_at="2026-12-02T00:00:00Z"),
        ]
        triages = [
            ProactiveTriageRecord(
                dedupe_key="kube-lvl47:b-stale",
                issue_id="b-stale",
                repo="kube-lvl47",
                machine="archlinux",
                verdict="stale",
                reason="Already fixed on main",
                evidence="abc1234",
                bead_updated_at="2026-12-01T00:00:00Z",
                triaged_at=now - 60,
                snooze_until=now + 86400,
            ),
            ProactiveTriageRecord(
                dedupe_key="ansible:b-manual",
                issue_id="b-manual",
                repo="ansible",
                machine="archlinux",
                verdict="manual_decision",
                reason="Requires manual secret rotation",
                evidence="",
                bead_updated_at="2026-12-01T00:00:00Z",
                triaged_at=now - 60,
                snooze_until=now + 86400,
            ),
            ProactiveTriageRecord(
                dedupe_key="kube-lvl47:b-easy",
                issue_id="b-easy",
                repo="kube-lvl47",
                machine="archlinux",
                verdict="easy_fix",
                reason="One-line lint fix verified by subagent",
                evidence="file.yaml:12",
                bead_updated_at="2026-12-02T00:00:00Z",
                triaged_at=now - 60,
                snooze_until=now + 86400,
            ),
        ]

        plan = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            triage_records=triages,
            now=now,
        )
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["b-easy"])
        self.assertEqual([c.issue_id for c in plan.proposals], ["b-p3"])

        # Updating a manual_decision bead's timestamp invalidates the snooze so it gets re-triaged
        updated_cands = [
            ProactiveCandidate(issue_id="b-manual", title="Rotate secret", priority=1, status="open", repo="archlinux/ansible", repo_path="archlinux:/ansible", machine="archlinux", updated_at="2026-12-07T10:00:00Z"),
        ]
        plan2 = evaluate_proactive_tick(cfg, candidates=updated_cands, lanes=[], triage_records=triages, now=now)
        self.assertEqual([c.issue_id for c in plan2.proposals], ["b-manual"])

    def test_proactive_triage_cli_record_list_clear(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        db_path = self.tmp_path / "triage-cli.db"
        self.assertEqual(
            ctl_mod.main([
                "--db", str(db_path),
                "proactive", "triage", "record",
                "--repo", "archlinux/kube-lvl47",
                "--issue", "kube-86l5",
                "--verdict", "manual_decision",
                "--reason", "Waiver expiry check deferred until 2027-01-05",
                "--defer-until", "2027-01-05",
            ]),
            0,
        )
        ledger = FactoryLedger(db_path=db_path)
        rec = ledger.get_proactive_triage("kube-lvl47:kube-86l5")
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.verdict, "manual_decision")
        self.assertGreater(rec.snooze_until, 1_790_000_000.0)
        self.assertEqual(
            ctl_mod.main(["--db", str(db_path), "proactive", "triage", "clear", "--repo", "kube-lvl47", "--issue", "kube-86l5"]),
            0,
        )
        self.assertIsNone(ledger.get_proactive_triage("kube-lvl47:kube-86l5"))

    def test_gate10_subagent_tier_and_proactive_digest_annotation(self) -> None:
        from lib.jev_questions import FactoryJevRouter, load_jevgate
        from lib.proactive import compute_candidate_tier_facts, execute_proactive_plan, ProactiveTickPlan

        jg = load_jevgate()

        class _StubJev:
            def __init__(self, probs: dict[str, float]) -> None:
                self.probs = probs
                self.calls = 0

            def ask(self, _state, questions, **_kw):
                self.calls += 1
                return {k: jg.Noul(self.probs.get(k, 0.5)) for k in questions}

        class _Sink:
            def __init__(self) -> None:
                self.rows: list[dict] = []

            def write(self, rec: dict) -> None:
                self.rows.append(rec)

        now = 1_796_600_000.0
        c_dup1 = ProactiveCandidate(issue_id="kube-a", title="[kube/bay] EtcdWalFsyncVerySlow", priority=1, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux")
        c_dup2 = ProactiveCandidate(issue_id="kube-b", title="[kube/bay] EtcdWalFsyncVerySlow", priority=1, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux")
        c_future = ProactiveCandidate(issue_id="kube-c", title="Recheck waiver before 2027-01-05 expiry", priority=1, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux")
        c_deep = ProactiveCandidate(issue_id="kube-d", title="Debug subtle Flux controller deadlock", priority=1, status="open", repo="archlinux/kube-lvl47", repo_path="archlinux:/code/kube-lvl47", machine="archlinux")

        f_dup = compute_candidate_tier_facts(c_dup1, [c_dup1, c_dup2, c_future, c_deep], now=now)
        self.assertTrue(f_dup["has_exact_title_duplicate"])
        f_fut = compute_candidate_tier_facts(c_future, [c_dup1, c_dup2, c_future, c_deep], now=now)
        self.assertTrue(f_fut["mentions_future_date"])

        stub = _StubJev({"needs_deep_code_investigation": 0.91, "is_routine_or_clearly_bounded": 0.12})
        router = FactoryJevRouter(jev_client=stub, sink=_Sink(), active_gates={"subagent_tier": True})

        # Deterministic pre-screen avoids calling Jev for exact duplicates and future dates
        r_dup = router.gate10_subagent_tier(issue_id=c_dup1.issue_id, title=c_dup1.title, repo=c_dup1.repo, computed=f_dup)
        self.assertEqual(r_dup.decision["subagent_model"], "Gemini Helium (Low)")
        self.assertEqual(stub.calls, 0)

        r_deep = router.gate10_subagent_tier(issue_id=c_deep.issue_id, title=c_deep.title, repo=c_deep.repo, computed={"has_exact_title_duplicate": False, "mentions_future_date": False})
        self.assertEqual(r_deep.decision["subagent_model"], "Gemini Helium (Medium)")
        self.assertEqual(stub.calls, 1)

        # execute_proactive_plan embeds recommended_subagent_model in PROACTIVE_DIGEST
        ledger = FactoryLedger(db_path=self.tmp_path / "tier-digest.db")
        sent: list[str] = []
        plan = ProactiveTickPlan(proposals=(c_dup1, c_deep), available_slots=2)
        res = execute_proactive_plan(
            plan,
            ledger=ledger,
            spawn_local_fn=lambda _r, _i: {},
            notify_agent_fn=lambda msg: (sent.append(msg), True)[1],
            subagent_tier_fn=lambda c: {"subagent_model": "Gemini Helium (Medium)" if c.issue_id == "kube-d" else "Gemini Helium (Low)", "reason": "test"},
        )
        self.assertEqual(len(sent), 1)
        payload = json.loads(sent[0].split(" ", 1)[1])
        by_id = {p["issue_id"]: p for p in payload["proposals"]}
        self.assertEqual(by_id["kube-a"]["recommended_subagent_model"], "Gemini Helium (Low)")
        self.assertEqual(by_id["kube-d"]["recommended_subagent_model"], "Gemini Helium (Medium)")
        self.assertEqual(res["proposed"][1]["recommended_subagent_model"], "Gemini Helium (Medium)")


class TestMasterFallbackAndCapabilities(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def _make_git_repo(self, name: str, *, with_beads: bool = True, remote_url: str = "") -> Path:
        repo_dir = self.tmp_path / name
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
        if remote_url:
            subprocess.run(["git", "-C", str(repo_dir), "remote", "add", "origin", remote_url], check=True)
        if with_beads:
            (repo_dir / ".beads").mkdir(parents=True, exist_ok=True)
        return repo_dir

    def _host_caps(
        self,
        *,
        host_name: str = "bay-claw",
        capable: bool = True,
        reasons: tuple[str, ...] = (),
        hc_reachable: bool = True,
        forgejo_token_present: bool = True,
        tool_overrides: dict[str, bool] | None = None,
        free_ram_gb: float = 12.0,
        free_disk_gb: float = 80.0,
    ) -> HostCapabilities:
        tools = {tool: True for tool in DEFAULT_PROBE_TOOLS}
        if tool_overrides:
            tools.update(tool_overrides)
        return HostCapabilities(
            host_name=host_name,
            capable=capable,
            reasons=reasons,
            hc_reachable=hc_reachable,
            tools=tools,
            free_ram_gb=free_ram_gb,
            free_disk_gb=free_disk_gb,
            cpu_count=8,
            forgejo_token_present=forgejo_token_present,
            kube_contexts=("bay",),
            kube_watch_ready={"alerts": True, "renovate": forgejo_token_present, "cves": True},
        )

    def test_probe_host_capabilities_ready_and_blocked(self) -> None:
        kube_ready_repo = self.tmp_path / "kube-ready"
        (kube_ready_repo / "scripts").mkdir(parents=True, exist_ok=True)
        (kube_ready_repo / "scripts" / "cve-triage.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        ready = probe_host_capabilities(
            host_name="bay-claw",
            kube_repo=kube_ready_repo,
            token_file=self.tmp_path / "missing-token",
            env={"FORGEJO_TOKEN": "tok-test"},
            which_fn=lambda tool: f"/usr/bin/{tool}",
            hc_probe_fn=lambda _bin: True,
            ram_gb_fn=lambda: 8.5,
            disk_gb_fn=lambda _p: 45.0,
            kube_contexts_fn=lambda: ("bay", "vas"),
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
        )
        self.assertTrue(ready.capable)
        self.assertEqual(ready.reasons, ())
        self.assertTrue(ready.hc_reachable)
        self.assertTrue(ready.docker_daemon_ok)
        self.assertTrue(ready.docker_registry_auth)
        self.assertTrue(ready.forgejo_token_present)
        self.assertEqual(ready.kube_contexts, ("bay", "vas"))
        self.assertEqual(ready.kube_watch_ready, {"alerts": True, "renovate": True, "cves": True})

        missing_tools = {"agy", "bd"}
        blocked = probe_host_capabilities(
            host_name="bay-claw",
            kube_repo=self.tmp_path / "kube-missing",
            token_file=self.tmp_path / "missing-token",
            env={},
            which_fn=lambda tool: None if tool in missing_tools else f"/usr/bin/{tool}",
            hc_probe_fn=lambda _bin: False,
            ram_gb_fn=lambda: 1.5,
            disk_gb_fn=lambda _p: 4.0,
            kube_contexts_fn=lambda: (),
            docker_probe_fn=lambda: False,
            docker_registry_auth_fn=lambda: False,
        )
        self.assertFalse(blocked.capable)
        self.assertFalse(blocked.docker_daemon_ok)
        self.assertFalse(blocked.docker_registry_auth)
        self.assertIn("missing_tool:agy", blocked.reasons)
        self.assertIn("missing_tool:bd", blocked.reasons)
        self.assertIn("hc_unreachable", blocked.reasons)
        self.assertIn("low_ram:1.5gb<3.0gb", blocked.reasons)
        self.assertIn("low_disk:4.0gb<10.0gb", blocked.reasons)
        self.assertFalse(blocked.forgejo_token_present)
        self.assertEqual(blocked.kube_watch_ready, {"alerts": False, "renovate": False, "cves": False})

        partial = probe_host_capabilities(
            host_name="bay-claw",
            kube_repo=self.tmp_path / "kube-missing",
            token_file=self.tmp_path / "missing-token",
            env={},
            which_fn=lambda tool: f"/usr/bin/{tool}",
            hc_probe_fn=lambda _bin: True,
            ram_gb_fn=lambda: 8.0,
            disk_gb_fn=lambda _p: 50.0,
            kube_contexts_fn=lambda: ("bay",),
            docker_probe_fn=lambda: False,
            docker_registry_auth_fn=lambda: False,
        )
        self.assertTrue(partial.capable)
        self.assertTrue(partial.tools["docker"])
        self.assertFalse(partial.docker_daemon_ok)
        self.assertFalse(partial.docker_registry_auth)
        self.assertEqual(partial.kube_watch_ready, {"alerts": True, "renovate": False, "cves": False})

    def test_docker_daemon_and_harbor_auth_probes(self) -> None:
        self.assertFalse(probe_docker_daemon(which_fn=lambda _bin: None))
        self.assertTrue(
            probe_docker_daemon(
                which_fn=lambda _bin: "/usr/bin/docker",
                run_fn=lambda _cmd, _t: subprocess.CompletedProcess([], 0, stdout="29.1.3\n", stderr=""),
            )
        )
        self.assertFalse(
            probe_docker_daemon(
                which_fn=lambda _bin: "/usr/bin/docker",
                run_fn=lambda _cmd, _t: subprocess.CompletedProcess([], 1, stdout="", stderr="permission denied"),
            )
        )

        def _raise_timeout(_cmd, _t):
            raise subprocess.TimeoutExpired(cmd=["docker"], timeout=3.0)

        self.assertFalse(
            probe_docker_daemon(
                which_fn=lambda _bin: "/usr/bin/docker",
                run_fn=_raise_timeout,
            )
        )

        missing_cfg = self.tmp_path / "missing-docker.json"
        self.assertFalse(has_docker_registry_auth(docker_config_file=missing_cfg))

        empty_cfg = self.tmp_path / "empty-docker.json"
        empty_cfg.write_text(json.dumps({"auths": {"https://docker.butakov.su/": {}}}), encoding="utf-8")
        self.assertFalse(has_docker_registry_auth(docker_config_file=empty_cfg))

        valid_cfg = self.tmp_path / "valid-docker.json"
        valid_cfg.write_text(
            json.dumps({"auths": {"docker.butakov.su": {"auth": "dXNlcjpwYXNz"}}}),
            encoding="utf-8",
        )
        self.assertTrue(has_docker_registry_auth(docker_config_file=valid_cfg))

        docker_dir = self.tmp_path / "docker-env"
        docker_dir.mkdir(parents=True, exist_ok=True)
        (docker_dir / "config.json").write_text(
            json.dumps({"credHelpers": {"docker.butakov.su": "secretservice"}}),
            encoding="utf-8",
        )
        self.assertTrue(has_docker_registry_auth(env={"DOCKER_CONFIG": str(docker_dir)}))

        host_no_daemon = self._host_caps(tool_overrides={"docker": True})
        host_no_daemon = HostCapabilities(**{**host_no_daemon.to_dict(), "docker_daemon_ok": False, "docker_registry_auth": False})
        ci_repo = self._make_git_repo(
            "ci-images-daemon-down",
            with_beads=True,
            remote_url="https://forgejo.example/linroot/ci-images.git",
        )
        ci_blocked = check_repo_capability(
            ci_repo,
            host_no_daemon,
            policy_resolver=lambda p: RepoPolicy(
                repo_root=str(p),
                repo_name="ci-images",
                default_branch="main",
                delivery_style="pr_ci",
                has_ci=False,
                has_ship_script=False,
            ),
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertFalse(ci_blocked.capable)
        self.assertIn("docker_daemon_unreachable", ci_blocked.reasons)
        self.assertNotIn("missing_tool:docker", ci_blocked.reasons)

        rendered = format_capabilities_text(host_no_daemon, [ci_blocked])
        self.assertIn("docker_daemon=no", rendered)
        self.assertIn("harbor_auth=no", rendered)
        self.assertIn("sops_age_key=no", rendered)
        self.assertIn("docker_daemon_unreachable", rendered)

    def test_sops_capability_and_age_key_probe(self) -> None:
        from lib.capabilities import DEFAULT_REPO_REQUIREMENTS, has_sops_age_key

        self.assertIn("sops", DEFAULT_PROBE_TOOLS)
        self.assertIn("sops", DEFAULT_REPO_REQUIREMENTS["kube-lvl47"]["optional_tools"])

        missing_key = self.tmp_path / "missing-keys.txt"
        self.assertFalse(has_sops_age_key(key_file=missing_key, env={}))
        self.assertTrue(has_sops_age_key(key_file=missing_key, env={"SOPS_AGE_KEY": "AGE-SECRET-KEY-1TEST"}))

        empty_key = self.tmp_path / "empty-keys.txt"
        empty_key.write_text("   \n", encoding="utf-8")
        self.assertFalse(has_sops_age_key(key_file=empty_key, env={}))

        valid_key = self.tmp_path / "keys.txt"
        valid_key.write_text("AGE-SECRET-KEY-1TEST\n", encoding="utf-8")
        self.assertTrue(has_sops_age_key(key_file=missing_key, env={"SOPS_AGE_KEY_FILE": str(valid_key)}))
        self.assertTrue(has_sops_age_key(key_file=valid_key, env={}))

        host_with_sops = probe_host_capabilities(
            host_name="bay-claw",
            kube_repo=self.tmp_path / "kube-repo",
            token_file=self.tmp_path / "missing-token",
            env={},
            which_fn=lambda tool: f"/usr/local/bin/{tool}",
            hc_probe_fn=lambda _bin: True,
            ram_gb_fn=lambda: 16.0,
            disk_gb_fn=lambda _p: 80.0,
            kube_contexts_fn=lambda: ("bay",),
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
            sops_age_key_file=valid_key,
        )
        self.assertTrue(host_with_sops.tools["sops"])
        self.assertTrue(host_with_sops.sops_age_key_present)
        self.assertIn("sops_age_key=yes", format_capabilities_text(host_with_sops, []))

    def test_check_repo_capability_dotfiles_kube_ci_images(self) -> None:
        dotfiles_no_beads = self._make_git_repo(
            "dotfiles-bad",
            with_beads=False,
            remote_url="https://forgejo.example/linroot/dotfiles.git",
        )
        dotfiles_policy = lambda p: RepoPolicy(
            repo_root=str(p),
            repo_name="dotfiles",
            default_branch="main",
            delivery_style="local_squash_no_ci",
            has_ci=False,
            has_ship_script=False,
        )
        host_ok = self._host_caps(tool_overrides={"docker": False})

        dot_fail = check_repo_capability(
            dotfiles_no_beads,
            host_ok,
            policy_resolver=dotfiles_policy,
            git_auth_fn=lambda _p, _u, _tok: (False, "missing_git_push_auth"),
        )
        self.assertFalse(dot_fail.capable)
        self.assertFalse(dot_fail.has_beads)
        self.assertIn("missing_beads", dot_fail.reasons)
        self.assertIn("missing_git_push_auth", dot_fail.reasons)

        dotfiles_good = self._make_git_repo(
            "dotfiles",
            with_beads=True,
            remote_url="https://forgejo.example/linroot/dotfiles.git",
        )
        dot_pass = check_repo_capability(
            dotfiles_good,
            host_ok,
            policy_resolver=dotfiles_policy,
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertTrue(dot_pass.capable)
        self.assertTrue(dot_pass.has_beads)
        self.assertEqual(dot_pass.delivery_style, "local_squash_no_ci")
        self.assertEqual(dot_pass.reasons, ())

        kube_repo = self.tmp_path / "kube-lvl47"
        kube_repo.mkdir(parents=True, exist_ok=True)
        for git_args in (
            ["init", "-b", "main"],
            ["config", "user.name", "linroot"],
            ["config", "user.email", "nevalions@gmail.com"],
        ):
            subprocess.run(["git", *git_args], cwd=str(kube_repo), check=True, capture_output=True)
        (kube_repo / ".beads").mkdir(parents=True, exist_ok=True)
        (kube_repo / "README.md").write_text("kube\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(kube_repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(kube_repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://forgejo.example/linroot/kube-lvl47.git"],
            cwd=str(kube_repo),
            check=True,
            capture_output=True,
        )
        kube_policy = lambda p: RepoPolicy(
            repo_root=str(p),
            repo_name="kube-lvl47",
            default_branch="main",
            delivery_style="pr_ci",
            has_ci=True,
            has_ship_script=False,
        )
        host_no_token = self._host_caps(forgejo_token_present=False, tool_overrides={"docker": False})
        kube_fail = check_repo_capability(
            kube_repo,
            host_no_token,
            policy_resolver=kube_policy,
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertFalse(kube_fail.capable)
        self.assertIn("missing_forgejo_token", kube_fail.reasons)

        kube_pass = check_repo_capability(
            kube_repo,
            host_ok,
            policy_resolver=kube_policy,
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertTrue(kube_pass.capable)
        self.assertEqual(kube_pass.reasons, ())

        ci_repo = self._make_git_repo(
            "ci-images",
            with_beads=True,
            remote_url="https://forgejo.example/linroot/ci-images.git",
        )
        ci_no_ci_fail = check_repo_capability(
            ci_repo,
            host_ok,
            policy_resolver=lambda p: RepoPolicy(
                repo_root=str(p),
                repo_name="ci-images",
                default_branch="main",
                delivery_style="pr_ci",
                has_ci=False,
                has_ship_script=False,
            ),
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertFalse(ci_no_ci_fail.capable)
        self.assertIn("missing_tool:docker", ci_no_ci_fail.reasons)
        self.assertIn("docker", ci_no_ci_fail.missing_tools)

        ci_with_ci_pass = check_repo_capability(
            ci_repo,
            host_ok,
            policy_resolver=lambda p: RepoPolicy(
                repo_root=str(p),
                repo_name="ci-images",
                default_branch="main",
                delivery_style="pr_ci",
                has_ci=True,
                has_ship_script=False,
            ),
            git_auth_fn=lambda _p, _u, _tok: (True, ""),
        )
        self.assertTrue(ci_with_ci_pass.capable)
        self.assertTrue(ci_with_ci_pass.has_ci)
        self.assertEqual(ci_with_ci_pass.reasons, ())

    def test_worker_first_routing_prevents_master_stealing_when_worker_online(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            allow_repos=("dotfiles",),
            master_allow_repos=("dotfiles",),
            master_spawn_policy="when_no_workers",
            max_auto_lanes=3,
            master_max_auto_lanes=1,
        )
        cands = [
            ProactiveCandidate(
                issue_id="dot-shared",
                title="Shared bead newer on master",
                priority=1,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                machine="",
                updated_at="2026-12-07T12:00:00Z",
            ),
            ProactiveCandidate(
                issue_id="dot-shared",
                title="Shared bead on worker",
                priority=1,
                status="open",
                repo="archlinux/dotfiles",
                repo_path="archlinux:/home/linroot/dotfiles",
                machine="archlinux",
                updated_at="2026-12-01T12:00:00Z",
            ),
            ProactiveCandidate(
                issue_id="dot-local",
                title="Master local-only bead",
                priority=1,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                machine="",
                updated_at="2026-12-07T12:00:00Z",
            ),
        ]
        plan = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            fleet_role="master",
            online_workers=("archlinux",),
        )
        self.assertEqual(plan.execution_mode, "workers")
        self.assertEqual(plan.online_workers, ("archlinux",))
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["dot-shared"])
        self.assertEqual(plan.spawn_actions[0].machine, "archlinux")
        self.assertEqual(
            plan.skipped_incapable,
            (
                {
                    "issue_id": "dot-local",
                    "repo": "dotfiles",
                    "repo_path": "/home/linroot/dotfiles",
                    "reasons": ["waiting_for_worker"],
                },
            ),
        )

    def test_worker_max_auto_lanes_caps_per_worker_spawns(self) -> None:
        host_ok = self._host_caps()
        cfg = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            allow_repos=("dotfiles",),
            master_allow_repos=("dotfiles",),
            master_spawn_policy="always",
            max_auto_lanes=3,
            master_max_auto_lanes=2,
            worker_max_auto_lanes=1,
        )
        cands = [
            ProactiveCandidate(
                issue_id="a-1",
                title="Arch 1",
                priority=1,
                status="open",
                repo="archlinux/dotfiles",
                repo_path="archlinux:/home/linroot/dotfiles",
                machine="archlinux",
            ),
            ProactiveCandidate(
                issue_id="a-2",
                title="Arch 2",
                priority=1,
                status="open",
                repo="archlinux/dotfiles",
                repo_path="archlinux:/home/linroot/dotfiles",
                machine="archlinux",
            ),
            ProactiveCandidate(
                issue_id="o-1",
                title="Other worker 1",
                priority=1,
                status="open",
                repo="vas/dotfiles",
                repo_path="vas:/home/linroot/dotfiles",
                machine="vas",
            ),
            ProactiveCandidate(
                issue_id="m-1",
                title="Master 1",
                priority=2,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                machine="",
            ),
            ProactiveCandidate(
                issue_id="m-2",
                title="Master 2",
                priority=2,
                status="open",
                repo="dotfiles",
                repo_path="/home/linroot/dotfiles",
                machine="",
            ),
        ]
        plan = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            fleet_role="master",
            online_workers=("archlinux", "vas"),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
        )
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["a-1", "o-1", "m-1"])

        existing_arch_lane = LaneRecord(
            lane_id="dotfiles-a-0",
            issue_id="a-0",
            repo_root="/home/linroot/dotfiles",
            repo_name="dotfiles",
            worktree_path="/tmp/wt/a-0",
            branch="factory/a-0",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="local_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="ws1",
            orch_pane=None,
            brain_pane="p1",
            build_pane="p2",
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
            created_at=100.0,
            updated_at=100.0,
            completed_at=None,
            machine="archlinux",
        )
        plan_with_existing = evaluate_proactive_tick(
            cfg,
            candidates=[cands[0], cands[1], cands[3], cands[4]],
            lanes=[existing_arch_lane],
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
        )
        self.assertEqual([c.issue_id for c in plan_with_existing.spawn_actions], ["m-1", "m-2"])

    def test_master_fallback_auto_spawn_when_no_workers_and_capable(self) -> None:
        host_ok = self._host_caps()
        c1 = ProactiveCandidate(
            issue_id="dot-1",
            title="First task",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
        )
        c2 = ProactiveCandidate(
            issue_id="kube-1",
            title="Second task",
            priority=1,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            machine="",
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            max_auto_lanes=2,
            master_spawn_policy="when_no_workers",
            master_max_auto_lanes=1,
            master_allow_repos=("dotfiles", "kube-lvl47"),
        )
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[c1, c2],
            lanes=[],
            fleet_role="master",
            online_workers=(),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
        )
        self.assertEqual(plan.execution_mode, "master_fallback")
        self.assertTrue(plan.host_capable)
        self.assertEqual(plan.available_slots, 1)
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["dot-1"])

        cfg_never = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            max_auto_lanes=2,
            master_spawn_policy="never",
            master_max_auto_lanes=1,
            master_allow_repos=("dotfiles", "kube-lvl47"),
        )
        plan_never = evaluate_proactive_tick(
            cfg_never,
            candidates=[c1, c2],
            lanes=[],
            fleet_role="master",
            online_workers=(),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
        )
        self.assertEqual(plan_never.execution_mode, "master_fallback_disabled")
        self.assertEqual(plan_never.spawn_actions, ())

        from lib.ledger import ProactiveTriageRecord

        manual_rec = ProactiveTriageRecord(
            dedupe_key="dotfiles:dot-1",
            issue_id="dot-1",
            repo="dotfiles",
            machine="",
            verdict="manual_decision",
            reason="deferred waiver check",
            evidence="defer",
            bead_updated_at="",
            triaged_at=1000.0,
            snooze_until=9999999999.0,
        )
        plan_manual = evaluate_proactive_tick(
            cfg,
            candidates=[c1, c2],
            lanes=[],
            triage_records=[manual_rec],
            now=2000.0,
            fleet_role="master",
            online_workers=(),
            host_capabilities=host_ok,
            repo_capability_fn=lambda _c: True,
        )
        self.assertEqual([c.issue_id for c in plan_manual.spawn_actions], ["kube-1"])

    def test_master_fallback_blocked_by_host_or_repo_capability(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            max_auto_lanes=2,
            max_proposals_per_tick=3,
            master_spawn_policy="when_no_workers",
            master_max_auto_lanes=1,
            master_allow_repos=("dotfiles", "kube-lvl47"),
        )
        c_kube = ProactiveCandidate(
            issue_id="kube-1",
            title="Kube task",
            priority=1,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            machine="",
        )
        c_dot = ProactiveCandidate(
            issue_id="dot-2",
            title="Dotfiles task",
            priority=2,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
        )

        blocked_host = self._host_caps(
            capable=False,
            reasons=("hc_unreachable", "low_ram:1.5gb<3.0gb"),
            hc_reachable=False,
            free_ram_gb=1.5,
        )
        blocked_plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_kube, c_dot],
            lanes=[],
            fleet_role="master",
            online_workers=(),
            host_capabilities=blocked_host,
        )
        self.assertEqual(blocked_plan.execution_mode, "master_fallback_blocked")
        self.assertFalse(blocked_plan.host_capable)
        self.assertEqual(blocked_plan.spawn_actions, ())
        self.assertEqual(blocked_plan.host_block_reasons, ("hc_unreachable", "low_ram:1.5gb<3.0gb"))
        self.assertEqual([c.issue_id for c in blocked_plan.proposals], ["kube-1", "dot-2"])

        host_ok = self._host_caps()

        def repo_cap(cand: ProactiveCandidate) -> RepoCapability:
            if cand.issue_id == "kube-1":
                return RepoCapability(
                    repo_name="kube-lvl47",
                    repo_path=cand.repo_path,
                    capable=False,
                    reasons=("missing_forgejo_token",),
                )
            return RepoCapability(
                repo_name="dotfiles",
                repo_path=cand.repo_path,
                capable=True,
                reasons=(),
            )

        partial_plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_kube, c_dot],
            lanes=[],
            fleet_role="master",
            online_workers=(),
            host_capabilities=host_ok,
            repo_capability_fn=repo_cap,
        )
        self.assertEqual(partial_plan.execution_mode, "master_fallback")
        self.assertEqual([c.issue_id for c in partial_plan.spawn_actions], ["dot-2"])
        self.assertEqual(
            partial_plan.skipped_incapable,
            (
                {
                    "issue_id": "kube-1",
                    "repo": "kube-lvl47",
                    "repo_path": "/home/linroot/code/kube-lvl47",
                    "reasons": ["missing_forgejo_token"],
                },
            ),
        )

    def test_controller_tick_proactive_master_fallback_and_remote_branch_guard(self) -> None:
        from lib.jev_questions import FactoryJevRouter

        tmp_repo = self._make_git_repo("dotfiles", with_beads=True)
        offline_snap = RemoteHostSnapshot(
            machine="archlinux",
            state="disconnected",
            ok=False,
            role="worker",
            error="ssh timeout",
        )
        issue = BeadIssue(
            id="dot-fb-1",
            title="Fallback task",
            status="open",
            priority=1,
            repo="dotfiles",
            repo_path=str(tmp_repo),
            machine="",
        )
        local_beads_snap = {
            "repos_scanned": 1,
            "repos_with_beads": 1,
            "repo_paths": [str(tmp_repo)],
            "issues": [issue],
            "closed_issues": {},
            "status_counts": {"open": 1},
            "errors": {},
        }
        host_ok = self._host_caps()
        repo_ok = RepoCapability(
            repo_name="dotfiles",
            repo_path=str(tmp_repo),
            capable=True,
            reasons=(),
            delivery_style="local_squash_no_ci",
            has_beads=True,
        )
        pcfg = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            max_auto_lanes=2,
            master_spawn_policy="when_no_workers",
            master_max_auto_lanes=1,
            master_allow_repos=("dotfiles",),
        )
        fcfg = FleetConfig(role="master", host_name="bay-claw")

        ledger1 = FactoryLedger(db_path=self.tmp_path / "ctrl-fallback-1.db")
        ctl1 = FactoryController(
            ledger=ledger1,
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(active_gates={}, calibration_log=self.tmp_path / "jev1.jsonl"),
            dry_run=False,
            fleet_config=fcfg,
            proactive_config=pcfg,
        )
        spawn_calls: list[tuple[Path, str, bool, bool]] = []

        def fake_spawn(repo_path: Path, issue_id: str, *, focus: bool = True, attach_herdr_if_reachable: bool = False) -> LaneRecord:
            spawn_calls.append((repo_path, issue_id, focus, attach_herdr_if_reachable))
            now = time.time()
            return LaneRecord(
                lane_id=issue_id,
                issue_id=issue_id,
                repo_root=str(repo_path),
                repo_name="dotfiles",
                worktree_path=str(self.tmp_path / "wt" / issue_id),
                branch=f"factory/{issue_id}",
                base_branch="main",
                base_sha="deadbeef",
                delivery_mode="local_squash_no_ci",
                delivery_style="local_squash_no_ci",
                lane_count=1,
                builder_model="gpt-5",
                workspace_id="sp-fb",
                orch_pane=None,
                brain_pane=None,
                build_pane="p-fb",
                pi_run_id=None,
                stage="BUILD",
                status="WORKING",
                repair_rounds=0,
                finding_counts={},
                ceo_wakes=0,
                human_escalations=0,
                jev_overrides=0,
                first_pass_accept=None,
                last_candidate_sha=None,
                last_ceo_wake_key=None,
                blocker_summary=None,
                created_at=now,
                updated_at=now,
                completed_at=None,
            )

        with (
            mock.patch.object(controller, "discover_local_bead_repos", return_value=[tmp_repo]),
            mock.patch.object(controller, "collect_local_beads", return_value=local_beads_snap),
            mock.patch.object(proactive, "list_labeled_ready_beads", return_value=[]),
            mock.patch.object(controller, "collect_fleet_snapshots", return_value=[offline_snap]),
            mock.patch.object(controller, "sync_fleet_beads", return_value={"summary": {"ok": True}, "offline_machines": ["archlinux"]}),
            mock.patch.object(ctl1, "_probe_host_capabilities", return_value=host_ok),
            mock.patch.object(controller, "check_repo_capability", return_value=repo_ok),
            mock.patch.object(controller, "has_remote_factory_branch", return_value=False),
            mock.patch.object(ctl1, "spawn", side_effect=fake_spawn),
        ):
            res1 = ctl1.tick_proactive(force=True)

        self.assertEqual(res1["errors"], [])
        self.assertEqual(res1["execution_mode"], "master_fallback")
        self.assertEqual(len(res1["spawned"]), 1)
        self.assertEqual(spawn_calls, [(tmp_repo, "dot-fb-1", False, True)])
        spawn_events = [ev for ev in ledger1.list_events() if ev.kind == "proactive_spawn"]
        self.assertEqual(len(spawn_events), 1)
        self.assertEqual(spawn_events[0].payload["execution_mode"], "master_fallback")
        self.assertEqual(spawn_events[0].payload["issue_id"], "dot-fb-1")

        ledger2 = FactoryLedger(db_path=self.tmp_path / "ctrl-fallback-2.db")
        ctl2 = FactoryController(
            ledger=ledger2,
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(active_gates={}, calibration_log=self.tmp_path / "jev2.jsonl"),
            dry_run=False,
            fleet_config=fcfg,
            proactive_config=pcfg,
        )
        with (
            mock.patch.object(controller, "discover_local_bead_repos", return_value=[tmp_repo]),
            mock.patch.object(controller, "collect_local_beads", return_value=local_beads_snap),
            mock.patch.object(proactive, "list_labeled_ready_beads", return_value=[]),
            mock.patch.object(controller, "collect_fleet_snapshots", return_value=[offline_snap]),
            mock.patch.object(controller, "sync_fleet_beads", return_value={"summary": {"ok": True}, "offline_machines": ["archlinux"]}),
            mock.patch.object(ctl2, "_probe_host_capabilities", return_value=host_ok),
            mock.patch.object(controller, "check_repo_capability", return_value=repo_ok),
            mock.patch.object(controller, "has_remote_factory_branch", return_value=True),
            mock.patch.object(ctl2, "spawn") as spawn_mock2,
        ):
            res2 = ctl2.tick_proactive(force=True)

        spawn_mock2.assert_not_called()
        self.assertEqual(res2["spawned"], [])
        self.assertEqual(
            res2["skipped_incapable"],
            [
                {
                    "issue_id": "dot-fb-1",
                    "repo": "dotfiles",
                    "repo_path": str(tmp_repo),
                    "reasons": ["remote_factory_branch_exists"],
                }
            ],
        )

    def test_controller_headless_hc_attach_without_hc_terminal_id(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "headless-attach.db")
        herdr = HerdrClient(dry_run=True, backend="app")
        ctl = FactoryController(ledger=ledger, herdr=herdr, dry_run=True)
        clean_env = {k: v for k, v in os.environ.items() if k not in ("HC_TERMINAL_ID", "FACTORY_HERDR_ATTACH")}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(ctl.herdr.backend_name, "app")
            self.assertFalse(ctl.herdr.is_inside_herdr())
            with mock.patch.object(controller, "_probe_hc", return_value=True):
                self.assertFalse(ctl._herdr_ready_for_worktree(attach_if_reachable=False))
                self.assertTrue(ctl._herdr_ready_for_worktree(attach_if_reachable=True))
            with mock.patch.object(controller, "_probe_hc", return_value=False):
                self.assertFalse(ctl._herdr_ready_for_worktree(attach_if_reachable=True))

    def test_cli_fleet_capabilities_and_proactive_init_master_flags(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        tmp_repo = self._make_git_repo("dotfiles", with_beads=True)
        fleet_cfg_path = self.tmp_path / "fleet.json"
        fleet.save_fleet_config(FleetConfig(role="master", host_name="bay-claw"), config_path=fleet_cfg_path)
        proactive_cfg_path = self.tmp_path / "proactive.json"
        host_ok = self._host_caps()

        cap_out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"FACTORY_PROACTIVE_CONFIG": str(proactive_cfg_path)}),
            mock.patch.object(ctl_mod, "probe_host_capabilities", return_value=host_ok),
            contextlib.redirect_stdout(cap_out),
        ):
            rc_cap = ctl_mod.main(
                [
                    "fleet",
                    "capabilities",
                    "--json",
                    "--repo",
                    str(tmp_repo),
                    "--config",
                    str(fleet_cfg_path),
                ]
            )
        self.assertEqual(rc_cap, 0)
        cap_data = json.loads(cap_out.getvalue())
        self.assertEqual(cap_data["fleet_role"], "master")
        self.assertTrue(cap_data["host"]["capable"])
        self.assertEqual(len(cap_data["repos"]), 1)
        self.assertEqual(cap_data["repos"][0]["repo_name"], "dotfiles")
        self.assertTrue(cap_data["repos"][0]["capable"])

        init_out = io.StringIO()
        with contextlib.redirect_stdout(init_out):
            rc_init = ctl_mod.main(
                [
                    "proactive",
                    "init",
                    "--master-spawn",
                    "when_no_workers",
                    "--master-max-lanes",
                    "1",
                    "--worker-max-lanes",
                    "1",
                    "--master-allow-repo",
                    "dotfiles",
                    "--master-allow-repo",
                    "kube-lvl47",
                    "--config",
                    str(proactive_cfg_path),
                ]
            )
        self.assertEqual(rc_init, 0)
        init_cfg = json.loads(init_out.getvalue())["config"]
        self.assertEqual(init_cfg["master_spawn_policy"], "when_no_workers")
        self.assertEqual(init_cfg["master_max_auto_lanes"], 1)
        self.assertEqual(init_cfg["worker_max_auto_lanes"], 1)
        self.assertEqual(init_cfg["master_allow_repos"], ["dotfiles", "kube-lvl47"])

        pause_out = io.StringIO()
        with contextlib.redirect_stdout(pause_out):
            rc_pause = ctl_mod.main(["proactive", "pause", "--config", str(proactive_cfg_path)])
        self.assertEqual(rc_pause, 0)
        pause_data = json.loads(pause_out.getvalue())
        self.assertTrue(pause_data["paused"])
        self.assertEqual(pause_data["config"]["master_spawn_policy"], "when_no_workers")
        self.assertEqual(pause_data["config"]["master_max_auto_lanes"], 1)
        self.assertEqual(pause_data["config"]["worker_max_auto_lanes"], 1)
        self.assertEqual(pause_data["config"]["master_allow_repos"], ["dotfiles", "kube-lvl47"])

        resume_out = io.StringIO()
        with contextlib.redirect_stdout(resume_out):
            rc_resume = ctl_mod.main(["proactive", "resume", "--config", str(proactive_cfg_path)])
        self.assertEqual(rc_resume, 0)
        resume_data = json.loads(resume_out.getvalue())
        self.assertFalse(resume_data["paused"])
        self.assertEqual(resume_data["config"]["master_spawn_policy"], "when_no_workers")
        self.assertEqual(resume_data["config"]["master_max_auto_lanes"], 1)
        self.assertEqual(resume_data["config"]["worker_max_auto_lanes"], 1)
        self.assertEqual(resume_data["config"]["master_allow_repos"], ["dotfiles", "kube-lvl47"])

        clear_out = io.StringIO()
        with contextlib.redirect_stdout(clear_out):
            rc_clear = ctl_mod.main(
                [
                    "proactive",
                    "init",
                    "--worker-max-lanes",
                    "-1",
                    "--config",
                    str(proactive_cfg_path),
                ]
            )
        self.assertEqual(rc_clear, 0)
        self.assertIsNone(json.loads(clear_out.getvalue())["config"]["worker_max_auto_lanes"])

    def test_master_poll_auto_revives_dead_worker_watch_with_cooldown(self) -> None:
        worker_ledger = FactoryLedger(db_path=self.tmp_path / "worker-dead-watch.db")
        worker_ledger.create_lane(
            lane_id="repo-w1",
            issue_id="repo-w1",
            repo_root=str(self.tmp_path),
            repo_name="repo",
            worktree_path=str(self.tmp_path),
            branch="factory/repo-w1",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="local_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="w1",
            orch_pane=None,
            brain_pane="w1:p1",
            build_pane="w1:p2",
            pi_run_id=None,
        )
        raw_snap = build_local_snapshot(
            worker_ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
            watch_running=False,
        )
        self.assertIs(raw_snap["watch_running"], False)
        snap_dead = deserialize_remote_snapshot("archlinux", raw_snap)
        self.assertIs(snap_dead.watch_running, False)
        self.assertIs(snap_dead.summary_dict()["watch_running"], False)

        master_ledger = FactoryLedger(db_path=self.tmp_path / "master-revive.db")
        master_ctl = FactoryController(
            ledger=master_ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
        )
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[snap_dead]),
            mock.patch("lib.controller.run_remote_factory_json", return_value={"action": "worker_restarted"}) as revive_mock,
        ):
            master_ctl._poll_fleet_master(force=True)
            master_ctl._poll_fleet_master(force=True)

        revive_mock.assert_called_once()
        self.assertEqual(revive_mock.call_args[0][0], "archlinux")
        self.assertEqual(revive_mock.call_args[0][1], ["up", "--worker"])
        events = master_ledger.list_events(kind="fleet_worker_watch_revived")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["machine"], "archlinux")


class TestProactiveReleaseAlerts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _make_release(
        *,
        release_id: str = "rel-1",
        repo_name: str = "myrepo",
        repo_slug: str = "linroot/myrepo",
        repo_root: str = "/tmp/myrepo",
        base_branch: str = "main",
        commit_sha: str = "abcdef1234567890abcdef1234567890abcdef12",
        status: str = "ci_failed",
        machine: str = "",
        issue_id: str | None = "myrepo-1",
        lane_id: str | None = "lane-orig",
        failed_checks: list[str] | None = None,
        error_summary: str | None = "CI failed: pytest",
        rollout_detail: str | None = "CI logs: /tmp/ci-report.json",
        updated_at: float = 1000.0,
    ) -> ReleaseRecord:
        return ReleaseRecord(
            release_id=release_id,
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=repo_root,
            repo_name=repo_name,
            repo_slug=repo_slug,
            base_branch=base_branch,
            commit_sha=commit_sha,
            pr_number=42,
            pr_url="https://git.example/linroot/myrepo/pulls/42",
            tag=None,
            status=status,
            ci_state="failure" if status == "ci_failed" else "success",
            ci_checks={"pytest": "failure"} if status == "ci_failed" else {},
            failed_checks=failed_checks if failed_checks is not None else (["pytest"] if status == "ci_failed" else []),
            risk_flags=[],
            stages=[],
            current_stage_idx=0,
            deploy_mode="none",
            deploy_pid=None,
            deploy_log_path=None,
            kube_pr_number=None,
            kube_pr_url=None,
            kube_merge_sha=None,
            previous_pins={},
            rollback_cmd=None,
            rollout_detail=rollout_detail,
            last_notified_key=None,
            error_summary=error_summary,
            created_at=900.0,
            updated_at=updated_at,
            completed_at=None,
            machine=machine,
        )

    def test_enriched_ci_failed_payload_preserves_legacy_and_rollout_detail(self) -> None:
        rel = self._make_release(machine="bay-claw")
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("myrepo",))
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[],
            releases=[rel],
            now=1200.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual(len(plan.release_alerts), 1)
        alert = plan.release_alerts[0]
        for key in ("release_id", "repo_name", "status", "machine", "error_summary"):
            self.assertIn(key, alert)
        self.assertEqual(alert["release_id"], "rel-1")
        self.assertEqual(alert["raw_release_id"], "rel-1")
        self.assertEqual(alert["repo_name"], "myrepo")
        self.assertEqual(alert["repo_slug"], "linroot/myrepo")
        self.assertEqual(alert["repo_root"], "/tmp/myrepo")
        self.assertEqual(alert["base_branch"], "main")
        self.assertEqual(alert["commit_sha"], rel.commit_sha)
        self.assertEqual(alert["failed_checks"], ["pytest"])
        self.assertEqual(alert["error_summary"], "CI failed: pytest")
        self.assertEqual(alert["rollout_detail"], "CI logs: /tmp/ci-report.json")
        self.assertEqual(alert["ci_log_report_path"], "/tmp/ci-report.json")
        self.assertEqual(alert["triage_issue_id"], "release-ci_failed-abcdef123456")
        self.assertNotIn(":", alert["triage_issue_id"])
        self.assertEqual(alert["dedupe_key"], "myrepo:release-ci_failed-abcdef123456")
        self.assertEqual(
            alert["ci_logs_cmd"],
            f"factory-ctl --on bay-claw ci-logs --repo linroot/myrepo --sha {rel.commit_sha} --json",
        )
        self.assertTrue(alert["can_auto_spawn"])
        self.assertTrue(alert["can_label_auto_factory"])
        self.assertEqual(alert["auto_spawn_block_reason"], "")

    def test_release_dedupe_cooldown_and_triage_snooze(self) -> None:
        local_rel = self._make_release(
            release_id="rel-local",
            machine="",
            repo_slug="",
            rollout_detail="",
            updated_at=1000.0,
        )
        remote_rel = self._make_release(
            release_id="bay-claw:rel-remote",
            machine="bay-claw",
            repo_slug="linroot/myrepo",
            rollout_detail="CI logs: /tmp/remote.json",
            updated_at=1005.0,
        )
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("myrepo",), cooldown_seconds=3600.0)
        plan1 = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[],
            releases=[local_rel, remote_rel],
            now=1200.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual(len(plan1.release_alerts), 1)
        self.assertEqual(plan1.release_alerts[0]["machine"], "bay-claw")
        self.assertEqual(plan1.release_alerts[0]["release_id"], "bay-claw:rel-remote")
        self.assertEqual(plan1.release_alerts[0]["raw_release_id"], "rel-remote")
        self.assertEqual(plan1.release_alerts[0]["ci_log_report_path"], "/tmp/remote.json")

        remote_label_cand = ProactiveCandidate(
            issue_id="myrepo-fix-remote",
            title="Fix remote CI",
            priority=1,
            status="open",
            repo="myrepo",
            repo_path="bay-claw:/tmp/myrepo",
            machine="bay-claw",
            labels=("release:rel-remote",),
        )
        plan_remote_suppressed = evaluate_proactive_tick(
            cfg,
            candidates=[remote_label_cand],
            lanes=[],
            releases=[remote_rel],
            now=1200.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual(len(plan_remote_suppressed.release_alerts), 0)

        ledger = FactoryLedger(db_path=self.tmp_path / "proactive-rel.db")
        res = execute_proactive_plan(
            plan1,
            ledger=ledger,
            spawn_local_fn=lambda _r, _i: {"ok": True},
            notify_agent_fn=lambda _msg: True,
        )
        self.assertEqual(len(res["release_alerts"]), 1)
        events = ledger.list_events(kind="proactive_release_alert")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["dedupe_key"], plan1.release_alerts[0]["dedupe_key"])

        plan2 = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[],
            releases=[remote_rel],
            recent_events=events,
            now=1500.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual(len(plan2.release_alerts), 0)

        deploy_rel = self._make_release(
            release_id="bay-claw:rel-deploy",
            status="deploy_failed",
            machine="bay-claw",
            updated_at=1510.0,
        )
        plan_status_scoped = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[],
            releases=[remote_rel, deploy_rel],
            recent_events=events,
            now=1520.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual([a["status"] for a in plan_status_scoped.release_alerts], ["deploy_failed"])
        self.assertFalse(plan_status_scoped.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan_status_scoped.release_alerts[0]["can_label_auto_factory"])

        triage_id = release_alert_triage_id(remote_rel)
        self.assertEqual(
            canonical_dedupe_key("", repo="myrepo", issue_id=triage_id),
            release_alert_dedupe_key(remote_rel),
        )
        self.assertEqual(canonical_dedupe_key(release_alert_dedupe_key(remote_rel)), release_alert_dedupe_key(remote_rel))
        triage_rec = ProactiveTriageRecord(
            dedupe_key=canonical_dedupe_key("", repo="myrepo", issue_id=triage_id),
            repo="myrepo",
            issue_id=triage_id,
            machine="",
            bead_updated_at="",
            verdict="stale",
            reason="runner flake",
            evidence="CI logs",
            triaged_at=1100.0,
            snooze_until=5000.0,
        )
        plan_snoozed = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[],
            releases=[remote_rel],
            triage_records=[triage_rec],
            now=2000.0,
            fleet_role="master",
            online_workers=("bay-claw",),
        )
        self.assertEqual(len(plan_snoozed.release_alerts), 0)

    def test_existing_fix_bead_and_lane_suppression_ignores_originating_closeout(self) -> None:
        rel = self._make_release(release_id="rel-99", issue_id="myrepo-orig", lane_id="lane-orig")
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("myrepo",))

        closeout_lane = LaneRecord(
            lane_id="lane-orig",
            issue_id="myrepo-orig",
            repo_root="/tmp/myrepo",
            repo_name="myrepo",
            worktree_path="/tmp/wt-orig",
            branch="factory/myrepo-orig",
            base_branch="main",
            base_sha="1111111111111111",
            delivery_mode="pr_ci",
            delivery_style="squash",
            lane_count=1,
            builder_model="sonnet",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage="CLOSEOUT",
            status="RUNNING",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=800.0,
            updated_at=900.0,
            completed_at=None,
        )
        unrelated_hex_cand = ProactiveCandidate(
            issue_id="myrepo-2",
            title="Investigate hash 012345abcdef123456 in other module",
            priority=2,
            status="open",
            repo="myrepo",
            repo_path="/tmp/myrepo",
        )
        other_repo_cand = ProactiveCandidate(
            issue_id="other-1",
            title="Fix post-merge CI (pytest) on otherrepo (abcdef12)",
            priority=1,
            status="open",
            repo="otherrepo",
            repo_path="/tmp/otherrepo",
        )
        plan_not_suppressed = evaluate_proactive_tick(
            cfg,
            candidates=[unrelated_hex_cand, other_repo_cand],
            lanes=[closeout_lane],
            releases=[rel],
            now=1200.0,
        )
        self.assertEqual(len(plan_not_suppressed.release_alerts), 1)

        fix_cand = ProactiveCandidate(
            issue_id="myrepo-fix1",
            title="Fix post-merge CI (pytest) on myrepo (abcdef12)",
            priority=1,
            status="open",
            repo="myrepo",
            repo_path="/tmp/myrepo",
            labels=("ci-fix",),
        )
        plan_suppressed_by_bead = evaluate_proactive_tick(
            cfg,
            candidates=[fix_cand],
            lanes=[closeout_lane],
            releases=[rel],
            now=1200.0,
        )
        self.assertEqual(len(plan_suppressed_by_bead.release_alerts), 0)

        label_cand = ProactiveCandidate(
            issue_id="myrepo-fix2",
            title="Unrelated title",
            priority=1,
            status="open",
            repo="myrepo",
            repo_path="/tmp/myrepo",
            labels=("release:rel-99",),
        )
        plan_suppressed_by_label = evaluate_proactive_tick(
            cfg,
            candidates=[label_cand],
            lanes=[],
            releases=[rel],
            now=1200.0,
        )
        self.assertEqual(len(plan_suppressed_by_label.release_alerts), 0)

        unrelated_lane = LaneRecord(
            lane_id="lane-feat-1",
            issue_id="myrepo-feat1",
            repo_root="/tmp/myrepo",
            repo_name="myrepo",
            worktree_path="/tmp/wt-feat",
            branch="factory/myrepo-feat1",
            base_branch="main",
            base_sha=rel.commit_sha,
            delivery_mode="pr_ci",
            delivery_style="squash",
            lane_count=1,
            builder_model="sonnet",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage="BUILD",
            status="RUNNING",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=1050.0,
            updated_at=1100.0,
            completed_at=None,
        )
        plan_not_suppressed_by_unrelated_lane = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[closeout_lane, unrelated_lane],
            releases=[rel],
            now=1200.0,
        )
        self.assertEqual(len(plan_not_suppressed_by_unrelated_lane.release_alerts), 1)

        fix_lane = LaneRecord(
            lane_id="lane-fix-1",
            issue_id="myrepo-fix3",
            repo_root="/tmp/myrepo",
            repo_name="myrepo",
            worktree_path="/tmp/wt-fix",
            branch="factory/ci-fix-abcdef12",
            base_branch="main",
            base_sha=rel.commit_sha,
            delivery_mode="pr_ci",
            delivery_style="squash",
            lane_count=1,
            builder_model="sonnet",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage="BUILD",
            status="RUNNING",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=1050.0,
            updated_at=1100.0,
            completed_at=None,
        )
        plan_suppressed_by_lane = evaluate_proactive_tick(
            cfg,
            candidates=[],
            lanes=[closeout_lane, fix_lane],
            releases=[rel],
            now=1200.0,
        )
        self.assertEqual(len(plan_suppressed_by_lane.release_alerts), 0)

    def test_release_alert_bounding_ordering_and_policy_flags(self) -> None:
        r_wait = self._make_release(release_id="r1", commit_sha="11111111aaaa", status="await_deploy_approval", updated_at=1050.0)
        r_dep = self._make_release(release_id="r2", commit_sha="22222222bbbb", status="deploy_failed", updated_at=1040.0)
        r_roll = self._make_release(release_id="r3", commit_sha="33333333cccc", status="rollout_failed", updated_at=1030.0)
        r_ci = self._make_release(release_id="r4", commit_sha="44444444dddd", status="ci_failed", updated_at=1020.0)

        cfg_capped = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            allow_repos=("myrepo",),
            max_release_alerts_per_tick=3,
        )
        plan_capped = evaluate_proactive_tick(
            cfg_capped,
            candidates=[],
            lanes=[],
            releases=[r_wait, r_dep, r_roll, r_ci],
            now=1200.0,
        )
        self.assertEqual([a["status"] for a in plan_capped.release_alerts], ["ci_failed", "rollout_failed", "deploy_failed"])

        plan_propose = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose", allow_repos=("myrepo",)),
            candidates=[],
            lanes=[],
            releases=[r_ci],
            now=1200.0,
        )
        self.assertFalse(plan_propose.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan_propose.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan_propose.release_alerts[0]["auto_spawn_block_reason"], "mode_propose")

        plan_disallowed = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("otherrepo",)),
            candidates=[],
            lanes=[],
            releases=[r_ci],
            now=1200.0,
        )
        self.assertFalse(plan_disallowed.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan_disallowed.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan_disallowed.release_alerts[0]["auto_spawn_block_reason"], "repo_not_allowed")

        spawn_cand = ProactiveCandidate(
            issue_id="myrepo-9",
            title="Existing labeled task",
            priority=1,
            status="open",
            repo="myrepo",
            repo_path="/tmp/myrepo",
            labels=("auto-factory",),
        )
        plan_full_slots = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("myrepo",), max_auto_lanes=1),
            candidates=[spawn_cand],
            lanes=[],
            releases=[r_ci],
            now=1200.0,
        )
        self.assertEqual(len(plan_full_slots.spawn_actions), 1)
        self.assertFalse(plan_full_slots.release_alerts[0]["can_auto_spawn"])
        self.assertTrue(plan_full_slots.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan_full_slots.release_alerts[0]["auto_spawn_block_reason"], "no_available_slots")

        plan_master_blocked = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", master_allow_repos=("myrepo",)),
            candidates=[],
            lanes=[],
            releases=[r_ci],
            now=1200.0,
            fleet_role="master",
            online_workers=(),
            host_capabilities=HostCapabilities(
                host_name="bay-claw",
                hc_reachable=True,
                tools={},
                free_ram_gb=1.0,
                free_disk_gb=50.0,
                cpu_count=8,
                forgejo_token_present=True,
                kube_contexts=(),
                kube_watch_ready=True,
                capable=False,
                reasons=("low_ram",),
            ),
        )
        self.assertEqual(plan_master_blocked.execution_mode, "master_fallback_blocked")
        self.assertFalse(plan_master_blocked.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan_master_blocked.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan_master_blocked.release_alerts[0]["auto_spawn_block_reason"], "master_fallback_blocked")

        plan_master_ok = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", master_allow_repos=("myrepo",)),
            candidates=[],
            lanes=[],
            releases=[r_ci],
            now=1200.0,
            fleet_role="master",
            online_workers=(),
            host_capabilities=HostCapabilities(
                host_name="bay-claw",
                hc_reachable=True,
                tools={},
                free_ram_gb=16.0,
                free_disk_gb=50.0,
                cpu_count=8,
                forgejo_token_present=True,
                kube_contexts=(),
                kube_watch_ready=True,
                capable=True,
                reasons=(),
            ),
            repo_capability_fn=lambda _c: RepoCapability(repo_name="myrepo", repo_path="/tmp/myrepo", capable=True, reasons=()),
        )
        self.assertEqual(plan_master_ok.execution_mode, "master_fallback")
        self.assertTrue(plan_master_ok.release_alerts[0]["can_auto_spawn"])
        self.assertTrue(plan_master_ok.release_alerts[0]["can_label_auto_factory"])

        r_no_root = self._make_release(release_id="r5", commit_sha="55555555eeee", status="ci_failed", repo_root="", updated_at=1060.0)
        plan_missing_root = evaluate_proactive_tick(
            ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("myrepo",)),
            candidates=[],
            lanes=[],
            releases=[r_no_root],
            now=1200.0,
        )
        self.assertFalse(plan_missing_root.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan_missing_root.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan_missing_root.release_alerts[0]["auto_spawn_block_reason"], "missing_repo_root")

    def test_worker_max_auto_lanes_gates_ci_failed_release_alerts(self) -> None:
        r1 = self._make_release(
            release_id="arch-r1",
            commit_sha="aaaa1111bbbb",
            status="ci_failed",
            repo_name="repo1",
            repo_root="/tmp/repo1",
            machine="archlinux",
            updated_at=1060.0,
        )
        r2 = self._make_release(
            release_id="arch-r2",
            commit_sha="cccc2222dddd",
            status="ci_failed",
            repo_name="repo2",
            repo_root="/tmp/repo2",
            machine="archlinux",
            updated_at=1050.0,
        )
        plan = evaluate_proactive_tick(
            ProactiveConfig(
                enabled=True,
                mode="auto_spawn",
                allow_repos=("repo1", "repo2"),
                max_auto_lanes=3,
                master_max_auto_lanes=2,
                worker_max_auto_lanes=1,
            ),
            candidates=[],
            lanes=[],
            releases=[r1, r2],
            fleet_role="master",
            online_workers=("archlinux",),
            now=1200.0,
        )
        self.assertEqual([a["raw_release_id"] for a in plan.release_alerts], ["arch-r1", "arch-r2"])
        self.assertTrue(plan.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan.release_alerts[1]["can_auto_spawn"])
        self.assertEqual(plan.release_alerts[1]["auto_spawn_block_reason"], "no_available_slots")

    def test_file_bead_and_cli_bead_create(self) -> None:
        repo = self.tmp_path / "repo"
        repo.mkdir()
        captured_cmds: list[list[str]] = []

        def fake_run(cmd, cwd=None, **_kwargs):
            captured_cmds.append(list(cmd))
            if cmd[:2] == ["bd", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": "repo-42", "title": "Fix CI", "status": "open", "priority": 1, "issue_type": "bug"}),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_run):
            res = file_bead(
                repo,
                "Fix CI",
                description="Details",
                priority=1,
                issue_type="bug",
                labels=("auto-factory", "ci-fix"),
                push_dolt=False,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["issue_id"], "repo-42")
        self.assertFalse(res["dolt_pushed"])
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("-l", captured_cmds[0])
        self.assertIn("auto-factory", captured_cmds[0])
        self.assertIn("ci-fix", captured_cmds[0])

        ctl_mod = _load_factory_ctl_module()
        out = io.StringIO()
        captured_cmds.clear()
        with (
            mock.patch("lib.beads.subprocess.run", side_effect=fake_run),
            contextlib.redirect_stdout(out),
        ):
            rc = ctl_mod.main(
                [
                    "bead",
                    "create",
                    "--repo",
                    str(repo),
                    "--title",
                    "Fix CI via CLI",
                    "--priority",
                    "1",
                    "--type",
                    "bug",
                    "--label",
                    "ci-fix",
                    "--no-push",
                ]
            )
        self.assertEqual(rc, 0)
        cli_data = json.loads(out.getvalue())
        self.assertEqual(cli_data["issue_id"], "repo-42")
        self.assertEqual(cli_data["labels"], ["ci-fix"])

    def test_proactive_settings_and_prompt_release_alert_contract(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "settings.db")
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)
        hq_dir = self.tmp_path / "hq"
        hq_dir.mkdir()
        settings_path = ctl._write_proactive_settings(hq_dir)
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        allow = settings["permissions"]["allow"]
        self.assertIn("command(factory-ctl ci-logs)", allow)
        self.assertIn("command(factory-ctl release)", allow)
        self.assertIn("command(factory-ctl bead)", allow)

        prompt_text = (FACTORY_CFG_DIR / "prompts" / "proactive.md").read_text(encoding="utf-8")
        for token in (
            "release_alerts",
            "ci_failed",
            "factory-ctl [--on <node>] ci-logs",
            "factory-ctl --on <node> ci-logs --repo <owner/repo> --sha <sha> --json",
            "bead create",
            "triage_issue_id",
        ):
            self.assertIn(token, prompt_text)

    def test_proactive_proposal_persistence_fallback_and_timeout_escalation(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "prop-queue.db")
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=2, proposal_escalation_seconds=600.0)
        c1 = ProactiveCandidate(
            issue_id="dotfiles-p1",
            title="Need triage",
            priority=2,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )
        c2 = ProactiveCandidate(
            issue_id="dotfiles-p2",
            title="Second item",
            priority=2,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )

        # 1) Normal delivery to proactive agent saves a pending proposal without opening an alert immediately.
        t0 = 1_700_000_000.0
        plan1 = evaluate_proactive_tick(cfg, candidates=[c1], lanes=[], now=t0)
        execute_proactive_plan(
            plan1,
            ledger=ledger,
            spawn_local_fn=lambda _rp, iid: {"lane_id": iid},
            notify_agent_fn=lambda _msg: {"delivered": True, "target": "proactive"},
            now=t0,
        )
        pending = ledger.list_proactive_proposals(status="pending")
        self.assertEqual([p.issue_id for p in pending], ["dotfiles-p1"])
        self.assertEqual(pending[0].alert_id, "")
        self.assertEqual(ledger.list_alerts(open_only=True), [])

        # 2) If proactive stays un-triaged past proposal_escalation_seconds, reconcile escalates to a Bead-linked alert.
        rec_res = reconcile_proactive_proposals(
            ledger=ledger,
            lanes=[],
            triage_records=[],
            escalation_timeout_s=cfg.proposal_escalation_seconds,
            now=t0 + 700.0,
        )
        self.assertEqual(len(rec_res["escalated"]), 1)
        alerts = ledger.list_alerts(open_only=True)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].source, "proactive_timeout")
        self.assertEqual(alerts[0].issue_id, "dotfiles-p1")
        self.assertEqual(alerts[0].repo, "dotfiles")
        self.assertEqual(alerts[0].repo_path, "/home/linroot/dotfiles")
        prop_after = ledger.get_proactive_proposal("dotfiles:dotfiles-p1")
        assert prop_after is not None
        self.assertEqual(prop_after.alert_id, alerts[0].alert_id)

        # Escalated proposal suppresses repeated hourly PROACTIVE_DIGEST spam for the same bead.
        plan_repeat = evaluate_proactive_tick(
            cfg,
            candidates=[c1],
            lanes=[],
            pending_proposals=ledger.list_proactive_proposals(status="pending"),
            now=t0 + 5000.0,
        )
        self.assertEqual(plan_repeat.proposals, ())

        # 3) Fallback delivery to CEO (or failed delivery) immediately opens a persistent alert.
        plan2 = evaluate_proactive_tick(cfg, candidates=[c2], lanes=[], now=t0 + 100.0)
        execute_proactive_plan(
            plan2,
            ledger=ledger,
            spawn_local_fn=lambda _rp, iid: {"lane_id": iid},
            notify_agent_fn=lambda _msg: {"delivered": True, "target": "ceo"},
            now=t0 + 100.0,
        )
        alerts_now = ledger.list_alerts(open_only=True)
        c2_alerts = [a for a in alerts_now if a.issue_id == "dotfiles-p2"]
        self.assertEqual(len(c2_alerts), 1)
        self.assertEqual(c2_alerts[0].source, "proactive_fallback")

        # 4) Recording a snoozed triage verdict via CLI resolves both the proposal and the timeout/fallback alert.
        ctl_mod = _load_factory_ctl_module()
        with mock.patch("sys.stdout", new=io.StringIO()):
            rc = ctl_mod.main(
                [
                    "--db",
                    str(ledger.db_path),
                    "proactive",
                    "triage",
                    "record",
                    "--repo",
                    "dotfiles",
                    "--issue",
                    "dotfiles-p1",
                    "--verdict",
                    "manual_decision",
                    "--reason",
                    "Snoozed by operator",
                    "--snooze-hours",
                    "24",
                ]
            )
        self.assertEqual(rc, 0)
        prop_p1 = ledger.get_proactive_proposal("dotfiles:dotfiles-p1")
        assert prop_p1 is not None
        self.assertEqual(prop_p1.status, "triaged")
        self.assertEqual([a.issue_id for a in ledger.list_alerts(open_only=True)], ["dotfiles-p2"])

        # 5) `alert ack --issue` resolves the alert and dismisses the pending proposal.
        with mock.patch("sys.stdout", new=io.StringIO()):
            rc2 = ctl_mod.main(["--db", str(ledger.db_path), "alert", "ack", "--issue", "dotfiles-p2"])
        self.assertEqual(rc2, 0)
        self.assertEqual(ledger.list_alerts(open_only=True), [])
        prop_p2 = ledger.get_proactive_proposal("dotfiles:dotfiles-p2")
        assert prop_p2 is not None
        self.assertEqual(prop_p2.status, "dismissed")

        # 6) `proactive proposals --all` lists persisted proposal history cleanly.
        buf = io.StringIO()
        with mock.patch("sys.stdout", new=buf):
            rc3 = ctl_mod.main(["--db", str(ledger.db_path), "proactive", "proposals", "--all"])
        self.assertEqual(rc3, 0)
        listed = json.loads(buf.getvalue())["proposals"]
        self.assertEqual({p["issue_id"] for p in listed}, {"dotfiles-p1", "dotfiles-p2"})

    def test_extract_alert_bead_refs_parses_issue_multi_bead_and_in_repo_formats(self) -> None:
        self.assertEqual(
            extract_alert_bead_refs("Issue: kube-gz9a | Repo: kube-lvl47 (archlinux) | Why Now: bump"),
            (["kube-gz9a"], "kube-lvl47"),
        )
        self.assertEqual(
            extract_alert_bead_refs(
                "Beads: kube-1yg1p (192.168.10.13), kube-495m6 (192.168.10.241), kube-5p797 (192.168.10.21) in kube-lvl47. Reboot needed."
            ),
            (["kube-1yg1p", "kube-495m6", "kube-5p797"], "kube-lvl47"),
        )
        self.assertEqual(
            extract_alert_bead_refs("Bead: kube-wqty (bay 100.64.0.25:9100) in kube-lvl47. Reboot needed."),
            (["kube-wqty"], "kube-lvl47"),
        )
        self.assertEqual(
            extract_alert_bead_refs("Bead: ansible-k3p4 in ansible. Run drill."),
            (["ansible-k3p4"], "ansible"),
        )
        self.assertEqual(
            extract_alert_bead_refs("Plain text without header", title="Proposal: portals-2zi (retry API)"),
            (["portals-2zi"], ""),
        )
        self.assertEqual(
            extract_alert_bead_refs("Bead: kube-tcca (P1, kube-lvl47) | Why Now: etcd latency"),
            (["kube-tcca"], "kube-lvl47"),
        )
        self.assertEqual(
            extract_alert_bead_refs("Bead: ansible-md2t (P2, ansible, assignee: linroot) | Why Now: deferred"),
            (["ansible-md2t"], "ansible"),
        )

    def test_reconcile_stale_alerts_auto_clears_proposals_closed_beads_and_triaged_timeouts(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "stale-alerts.db")
        t0 = 1_700_000_000.0

        # 1) Legacy Proposal: ceo_notify alert already triaged as `work` -> resolves automatically.
        prop_triaged, _ = ledger.open_alert(
            "Proposal: kube-gz9a (grafana bump)",
            body="Issue: kube-gz9a | Repo: kube-lvl47 (archlinux) | Why Now: bump",
            source="ceo_notify",
            now=t0 - 1200.0,
        )
        triage_work = ProactiveTriageRecord(
            dedupe_key="kube-lvl47:kube-gz9a",
            issue_id="kube-gz9a",
            repo="kube-lvl47",
            machine="",
            verdict="work",
            reason="Backlog bump",
            evidence="monitoring.yaml",
            bead_updated_at="",
            snooze_until=t0 + 86400.0,
            triaged_at=t0 - 1500.0,
        )

        # 2) Legacy Proposal: ceo_notify alert older than 24h TTL without triage -> expires automatically.
        prop_expired, _ = ledger.open_alert(
            "Proposal: portals-2zi (retry endpoint)",
            body="Issue: portals-2zi | Repo: portals (archlinux) | Why Now: feature",
            source="ceo_notify",
            now=t0 - 90000.0,
        )

        # 3) Multi-bead HostRebootPendingTooLong alert: one bead still open -> stays open; once all close -> resolves.
        multi_keep, _ = ledger.open_alert(
            "[kube/bay] HostRebootPendingTooLong on 2 nodes",
            body="Beads: kube-1yg1p (192.168.10.13), kube-495m6 (192.168.10.241) in kube-lvl47. Reboot needed.",
            source="ceo_notify",
            now=t0 - 3600.0,
        )
        multi_closed, _ = ledger.open_alert(
            "[kube/bay] HostRebootPendingTooLong on closed nodes",
            body="Beads: kube-7gdva (bay), kube-8gwcf (vas) in kube-lvl47. Reboot needed.",
            source="ceo_notify",
            now=t0 - 3600.0,
        )

        # 4) proactive_timeout alert whose bead was now triaged `work` (default snooze, after alert opened).
        timeout_alert, _ = ledger.open_alert(
            "[proactive] P3 scrimmage-line scrimmage-line-ue8i: R-2",
            body="Bead: scrimmage-line-ue8i (scrimmage-line)\nNo triage verdict recorded after 129m.",
            source="proactive_timeout",
            issue_id="scrimmage-line-ue8i",
            repo="scrimmage-line",
            repo_path="/home/linroot/code/scrimmage-line",
            dedupe_key="scrimmage-line:scrimmage-line-ue8i",
            now=t0 - 600.0,
        )
        triage_recent_work = ProactiveTriageRecord(
            dedupe_key="scrimmage-line:scrimmage-line-ue8i",
            issue_id="scrimmage-line-ue8i",
            repo="scrimmage-line",
            machine="",
            verdict="work",
            reason="Blocked on R-1",
            evidence="bd show",
            bead_updated_at="",
            snooze_until=t0 + 86400.0,
            triaged_at=t0 - 60.0,
        )

        # 5) Real actionable manual_decision alert with open bead + protected wiki alert must stay open.
        manual_open, _ = ledger.open_alert(
            "Manual Security Op (P1): ansible-ixnj",
            body="Bead: ansible-ixnj in ansible. Rotate ansible-vault password.",
            source="ceo_notify",
            now=t0 - 3600.0,
        )
        wiki_keep, _ = ledger.open_alert(
            "Wiki delta failed",
            body="Broken markdown",
            source="wiki_queue_failed",
            dedupe_key="wiki:test",
            now=t0 - 100000.0,
        )

        local_beads = {
            "repo_paths": [
                "/home/linroot/code/kube-lvl47",
                "/home/linroot/code/ansible",
                "/home/linroot/code/portals",
                "/home/linroot/code/scrimmage-line",
            ],
            "errors": {},
            "issues": [
                BeadIssue(id="kube-gz9a", title="Grafana", status="open", priority=2, repo="kube-lvl47", repo_path="/home/linroot/code/kube-lvl47"),
                BeadIssue(id="kube-1yg1p", title="Reboot 1", status="open", priority=2, repo="kube-lvl47", repo_path="/home/linroot/code/kube-lvl47"),
                BeadIssue(id="ansible-ixnj", title="Rotate vault", status="open", priority=1, repo="ansible", repo_path="/home/linroot/code/ansible"),
                BeadIssue(id="portals-2zi", title="Retry API", status="open", priority=3, repo="portals", repo_path="/home/linroot/code/portals"),
                BeadIssue(id="scrimmage-line-ue8i", title="R-2", status="open", priority=3, repo="scrimmage-line", repo_path="/home/linroot/code/scrimmage-line"),
            ],
            "closed_issues": {
                "kube-lvl47:kube-495m6": "2026-12-12T08:00:00Z",
                "kube-lvl47:kube-7gdva": "2026-12-12T08:00:00Z",
                "kube-lvl47:kube-8gwcf": "2026-12-12T08:00:00Z",
            },
        }

        res = reconcile_stale_alerts(
            ledger=ledger,
            lanes=[],
            triage_records=[triage_work, triage_recent_work],
            local_beads_snapshot=local_beads,
            now=t0,
        )
        by_id = {r["alert_id"]: r["resolved_by"] for r in res}
        self.assertEqual(by_id.get(prop_triaged.alert_id), "triage_work")
        self.assertEqual(by_id.get(prop_expired.alert_id), "proposal_expired")
        self.assertEqual(by_id.get(multi_closed.alert_id), "bead_closed")
        self.assertEqual(by_id.get(timeout_alert.alert_id), "triage_work")
        self.assertNotIn(multi_keep.alert_id, by_id)
        self.assertNotIn(manual_open.alert_id, by_id)
        self.assertNotIn(wiki_keep.alert_id, by_id)
        self.assertEqual(
            {a.alert_id for a in ledger.list_alerts(open_only=True)},
            {multi_keep.alert_id, manual_open.alert_id, wiki_keep.alert_id},
        )

    def test_triage_record_work_without_snooze_flag_clears_timeout_and_proposal_alerts(self) -> None:
        ledger = FactoryLedger(db_path=self.tmp_path / "triage-clear.db")
        t0 = 1_700_000_000.0
        ledger.open_alert(
            "[proactive] P3 scrimmage-line scrimmage-line-juuj",
            body="Bead: scrimmage-line-juuj (scrimmage-line)\nNo triage verdict recorded after 129m.",
            source="proactive_timeout",
            issue_id="scrimmage-line-juuj",
            repo="scrimmage-line",
            dedupe_key="scrimmage-line:scrimmage-line-juuj",
            now=t0,
        )
        ledger.open_alert(
            "Proposal: scrimmage-line-juuj (survey UI)",
            body="Issue: scrimmage-line-juuj | Repo: scrimmage-line (archlinux) | Why Now: R-4",
            source="ceo_notify",
            now=t0,
        )
        ctl_mod = _load_factory_ctl_module()
        with mock.patch("sys.stdout", new=io.StringIO()):
            rc = ctl_mod.main(
                [
                    "--db",
                    str(ledger.db_path),
                    "proactive",
                    "triage",
                    "record",
                    "--repo",
                    "scrimmage-line",
                    "--issue",
                    "scrimmage-line-juuj",
                    "--verdict",
                    "work",
                    "--reason",
                    "Backlog feature",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(ledger.list_alerts(open_only=True), [])

    def test_fleet_snapshot_ships_and_aggregates_remote_token_usage(self) -> None:
        from lib.hq_snapshot import collect_hq_snapshot
        from lib.stats import compute_stats
        from lib.telemetry import sync_incremental_tokens

        worker_ledger = FactoryLedger(db_path=self.tmp_path / "tok-worker.db")
        wt = self.tmp_path / "wt-tok-1"
        wt.mkdir()
        lane = worker_ledger.create_lane(
            lane_id="repo-tok1",
            issue_id="tok1",
            repo_root="/tmp/repo",
            repo_name="repo",
            worktree_path=str(wt),
            branch="factory/tok1",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="sp-tok",
            orch_pane=None,
            brain_pane="p1",
            build_pane="p2",
            pi_run_id=None,
        )
        cal_log = self.tmp_path / "jev.jsonl"
        cal_log.write_text(
            json.dumps({"gate": "intake", "lane_id": lane.lane_id, "model": "jev-1", "input_tokens": 110, "cost_usd": 0.002})
            + "\n",
            encoding="utf-8",
        )
        brain_dir = self.tmp_path / "brain"
        sess_dir = brain_dir / "sess-tok-1" / ".system_generated" / "logs"
        sess_dir.mkdir(parents=True)
        (sess_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER", "content": f"cwd={wt} builder.md"}),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-hydrogen-medium",
                            "usage": {"input_tokens": 500, "cache_read_tokens": 200, "output_tokens": 150},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        sync_incremental_tokens(worker_ledger, calibration_log=cal_log, agy_brain_dir=brain_dir)
        worker_ledger.upsert_token_usage(
            lane_id="",
            scope="advisor_llm",
            runtime="opencode_go",
            role="kube_watch",
            model="deepseek-v4.1-flash",
            session_id="kw-1",
            status="observed",
            input_tokens=300,
            output_tokens=90,
            api_calls=1,
            source="opencode_api",
        )

        raw_snap = build_local_snapshot(
            worker_ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
        )
        self.assertGreaterEqual(len(raw_snap["token_usage"]), 3)
        remote_snap = deserialize_remote_snapshot("archlinux", raw_snap)
        by_scope = {r.scope: r for r in remote_snap.token_usage}
        self.assertEqual(by_scope["lane_agent"].lane_id, "archlinux:repo-tok1")
        self.assertEqual(by_scope["jev_gate"].lane_id, "archlinux:repo-tok1")
        self.assertEqual(by_scope["advisor_llm"].lane_id, "")
        self.assertEqual(remote_snap.summary_dict()["tokens_total"], 1350)

        master_ledger = FactoryLedger(db_path=self.tmp_path / "tok-master.db")
        hq = collect_hq_snapshot(
            beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}},
            ledger=master_ledger,
            stats_with_fleet_fn=lambda since_ts, extra_lanes, extra_tokens: compute_stats(
                master_ledger,
                since=since_ts,
                include_jev=False,
                extra_lanes=extra_lanes,
                extra_token_usage=extra_tokens,
            ),
            fleet_snapshots_fn=lambda: [remote_snap],
        )
        self.assertEqual(hq["kpis"]["tokens_total"], 1350)
        self.assertAlmostEqual(hq["kpis"]["cost_usd"], 0.002)
        self.assertEqual(hq["stats"]["tokens"]["by_scope"]["lane_agent"]["by_model"][0]["total_tokens"], 850)
        self.assertEqual(hq["stats"]["tokens"]["by_scope"]["jev_gate"]["by_model"][0]["total_tokens"], 110)
        self.assertEqual(hq["stats"]["tokens"]["by_scope"]["advisor_llm"]["by_model"][0]["total_tokens"], 390)

    def test_per_host_max_lanes_config_cli_and_fleet_aggregation(self) -> None:
        from lib.hq_snapshot import collect_hq_snapshot

        cfg_path = self.tmp_path / "worker-fleet.json"
        ctl_mod = _load_factory_ctl_module()

        buf = io.StringIO()
        with mock.patch("sys.stdout", new=buf):
            rc = ctl_mod.main(
                [
                    "fleet",
                    "init",
                    "--role",
                    "worker",
                    "--host-name",
                    "archlinux",
                    "--master",
                    "bay-claw",
                    "--max-lanes",
                    "6",
                    "--config",
                    str(cfg_path),
                ]
            )
        self.assertEqual(rc, 0)
        saved_payload = json.loads(buf.getvalue())
        self.assertEqual(saved_payload["config"]["max_lanes"], 6)

        loaded = load_fleet_config(config_path=cfg_path, env={})
        self.assertEqual(loaded.max_lanes, 6)
        self.assertEqual(resolve_max_lanes(fleet_config=loaded, env={}), 6)
        self.assertEqual(resolve_max_lanes(fleet_config=loaded, env={"FACTORY_MAX_LANES": "8"}), 8)
        self.assertEqual(resolve_max_lanes(3, fleet_config=loaded, env={"FACTORY_MAX_LANES": "8"}), 3)

        worker_ledger = FactoryLedger(db_path=self.tmp_path / "worker-6.db")
        for idx in range(6):
            worker_ledger.create_lane(
                lane_id=f"repo-i{idx}",
                issue_id=f"i{idx}",
                repo_root="/tmp/repo",
                repo_name="repo",
                worktree_path=f"/tmp/wt-{idx}",
                branch=f"factory/i{idx}",
                base_branch="main",
                base_sha="abc123",
                delivery_mode="deliver",
                delivery_style="direct_squash",
                lane_count=2,
                builder_model="gemini-4-hydrogen-medium",
                workspace_id=f"sp-{idx}",
                orch_pane=None,
                brain_pane=f"p{idx}a",
                build_pane=f"p{idx}b",
                pi_run_id=None,
            )

        with mock.patch.dict(os.environ, {"FACTORY_FLEET_CONFIG": str(cfg_path)}, clear=False):
            parser = ctl_mod.build_parser()
            ctl = ctl_mod._make_controller(parser.parse_args(["--db", str(worker_ledger.db_path), "status"]))
            self.assertEqual(ctl.max_lanes, 6)
            with self.assertRaises(RuntimeError) as ctx:
                ctl.spawn("/tmp/repo", "i6")
            self.assertIn("6 active lanes", str(ctx.exception))

        raw_snap = build_local_snapshot(worker_ledger, cfg=loaded, include_beads=False)
        self.assertEqual(raw_snap["max_lanes"], 6)
        remote_snap = deserialize_remote_snapshot("archlinux", raw_snap)
        self.assertEqual(remote_snap.max_lanes, 6)

        self.assertEqual(
            resolve_fleet_max_lanes(4, [remote_snap], is_master=True, local_active_lanes=0),
            6,
        )
        self.assertEqual(
            resolve_fleet_max_lanes(4, [remote_snap], is_master=True, local_active_lanes=1),
            10,
        )

        master_ledger = FactoryLedger(db_path=self.tmp_path / "master-hq.db")
        hq = collect_hq_snapshot(
            beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}},
            ledger=master_ledger,
            fleet_snapshots_fn=lambda: [remote_snap],
            max_lanes=4,
            is_master=True,
        )
        self.assertEqual(hq["max_lanes"], 6)
        self.assertEqual(hq["kpis"]["active_lanes"], 6)
        self.assertEqual(hq["kpis"]["max_lanes"], 6)

    def test_build_and_deserialize_federated_skills_snapshot(self) -> None:
        from lib.hq_snapshot import collect_hq_snapshot
        from lib.skills_report import compute_skills_report

        worker_ledger = FactoryLedger(db_path=self.tmp_path / "sk-worker.db")
        worker_ledger.upsert_skill_attempt_total(
            attempt_id="att-shared-1",
            task_hash="task-w-1",
            run_id="run-w-1",
            retry_round=0,
            source="live",
            runtime="agy",
            role="build",
            model="gemini-4-hydrogen-medium",
            measurement_status="observed",
            outcome="pass",
            elapsed_ms=2000,
            tool_calls=5,
            input_tokens=400,
            output_tokens=100,
        )
        worker_ledger.upsert_skill_observation(
            task_hash="task-w-1",
            attempt_id="att-shared-1",
            run_id="run-w-1",
            source="live",
            runtime="agy",
            role="build",
            model="gemini-4-hydrogen-medium",
            session_hash="sess-w-1",
            skill_id="check-agents",
            skill_revision="revw1",
            skill_tier="global",
            evidence_kind="loaded",
            read_count=2,
            outcome="pass",
            elapsed_ms=2000,
            tool_calls=5,
            input_tokens=400,
            output_tokens=100,
        )
        worker_ledger.upsert_skill_evaluation(
            eval_id="eval-shared-1",
            tier=1,
            source="eval",
            skill_id="check-agents",
            skill_revision="revw1",
            runtime="agy",
            model="gemini-4-hydrogen-medium",
            status="ok",
            verdict="pass",
        )

        raw_no_skills = build_local_snapshot(
            worker_ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
            include_skills=False,
        )
        self.assertEqual(raw_no_skills["skill_observations"], [])
        self.assertEqual(raw_no_skills["skill_attempt_totals"], [])
        self.assertEqual(raw_no_skills["skill_evaluations"], [])

        raw_snap = build_local_snapshot(
            worker_ledger,
            cfg=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
            include_beads=False,
        )
        self.assertEqual(len(raw_snap["skill_observations"]), 1)
        self.assertEqual(len(raw_snap["skill_attempt_totals"]), 1)
        self.assertEqual(len(raw_snap["skill_evaluations"]), 1)

        remote_snap = deserialize_remote_snapshot("archlinux", raw_snap)
        self.assertEqual(remote_snap.skill_observations[0].attempt_id, "archlinux:att-shared-1")
        self.assertEqual(remote_snap.skill_attempt_totals[0].attempt_id, "archlinux:att-shared-1")
        self.assertEqual(remote_snap.skill_evaluations[0].eval_id, "archlinux:eval-shared-1")

        master_ledger = FactoryLedger(db_path=self.tmp_path / "sk-master.db")
        master_ledger.upsert_skill_attempt_total(
            attempt_id="att-shared-1",
            task_hash="task-m-1",
            run_id="run-m-1",
            retry_round=0,
            source="live",
            runtime="agy",
            role="build",
            model="gemini-4-neon-high",
            measurement_status="observed",
            outcome="pass",
            input_tokens=200,
            output_tokens=50,
        )
        master_ledger.upsert_skill_observation(
            task_hash="task-m-1",
            attempt_id="att-shared-1",
            run_id="run-m-1",
            source="live",
            runtime="agy",
            role="build",
            model="gemini-4-neon-high",
            session_hash="sess-m-1",
            skill_id="check-agents",
            skill_revision="revw1",
            skill_tier="global",
            evidence_kind="loaded",
            read_count=1,
            outcome="pass",
            input_tokens=200,
            output_tokens=50,
        )

        hq = collect_hq_snapshot(
            beads_fn=lambda: {"repos_scanned": 0, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}},
            ledger=master_ledger,
            skills_with_fleet_fn=lambda since_ts, ex_obs, ex_tot, ex_ev: compute_skills_report(
                master_ledger,
                since=since_ts,
                extra_skill_observations=ex_obs,
                extra_skill_attempt_totals=ex_tot,
                extra_skill_evaluations=ex_ev,
            ),
            fleet_snapshots_fn=lambda: [remote_snap],
        )
        sk_tot = hq["skills"]["totals"]
        self.assertEqual(sk_tot["distinct_tasks"], 2)
        self.assertEqual(sk_tot["distinct_attempts"], 2)
        self.assertEqual(sk_tot["input_tokens"], 600)
        self.assertEqual(sk_tot["output_tokens"], 150)
        row = hq["skills"]["skills"][0]
        self.assertEqual(row["skill_id"], "check-agents")
        self.assertEqual(row["observed_loads"], 2)
        self.assertEqual(row["total_reads"], 3)
        self.assertEqual(row["tier1"]["status"], "ok")

    def test_fleet_push_pull_dedup_and_master_restart_idempotency(self) -> None:
        worker_ledger = FactoryLedger(db_path=self.tmp_path / "w_dedup.db")
        worker_cfg = FleetConfig(role="worker", host_name="asus-nix", master="archlinux")
        worker_herdr = HerdrClient(dry_run=False)
        worker_ctl = FactoryController(
            ledger=worker_ledger,
            herdr=worker_herdr,
            dry_run=False,
            fleet_config=worker_cfg,
        )
        worker_ledger.create_lane(
            lane_id="repo-dedup-1",
            issue_id="repo-dedup-1",
            repo_root=str(self.tmp_path),
            repo_name="repo",
            worktree_path=str(self.tmp_path),
            branch="task/dedup",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="gemini-4-hydrogen-low",
            workspace_id="w1",
            orch_pane="w1:p1",
            brain_pane="w1:p1",
            build_pane="w1:p2",
            pi_run_id=None,
        )
        lane = worker_ledger.update_lane("repo-dedup-1", stage="implement", status="NEEDS_CEO")
        with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(True, "archlinux/t32")):
            self.assertTrue(worker_ctl._wake_ceo(lane, "blk:dedup-1", {"event": "BLOCKED", "lane_id": "repo-dedup-1"}))

        pending = worker_ctl._collect_pending_ceo_packets()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["wake_key"], "blk:dedup-1")
        self.assertTrue(pending[0]["relayed_to_master"])

        master_db = self.tmp_path / "m_dedup.db"
        master_herdr1 = HerdrClient(dry_run=True)
        master_ctl1 = FactoryController(
            ledger=FactoryLedger(db_path=master_db),
            herdr=master_herdr1,
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="archlinux"),
        )
        remote_snap = deserialize_remote_snapshot(
            "asus-nix",
            {
                "host": "asus-nix",
                "role": "worker",
                "lanes": [],
                "releases": [],
                "open_alerts": [],
                "recent_events": [],
                "pending_ceo_packets": pending,
            },
        )
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[remote_snap]),
            mock.patch.object(master_herdr1, "agent_prompt") as prompt_mock1,
        ):
            master_ctl1._poll_fleet_master(force=True)
        prompt_mock1.assert_not_called()

        fallback_snap = deserialize_remote_snapshot(
            "asus-nix",
            {
                "host": "asus-nix",
                "role": "worker",
                "lanes": [],
                "releases": [],
                "open_alerts": [],
                "recent_events": [],
                "pending_ceo_packets": [
                    {
                        "event": "BLOCKED",
                        "lane_id": "repo-dedup-2",
                        "stage": "implement",
                        "wake_key": "blk:dedup-2",
                    }
                ],
            },
        )
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[fallback_snap]),
            mock.patch.object(master_herdr1, "agent_prompt") as prompt_mock_fb1,
        ):
            master_ctl1._poll_fleet_master(force=True)
        prompt_mock_fb1.assert_called_once()

        master_herdr2 = HerdrClient(dry_run=True)
        master_ctl2 = FactoryController(
            ledger=FactoryLedger(db_path=master_db),
            herdr=master_herdr2,
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="archlinux"),
        )
        with (
            mock.patch("lib.controller.collect_fleet_snapshots", return_value=[fallback_snap]),
            mock.patch.object(master_herdr2, "agent_prompt") as prompt_mock_fb2,
        ):
            master_ctl2._poll_fleet_master(force=True)
        prompt_mock_fb2.assert_not_called()


class TestMasterFleetPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="factory-fleet-persist-")
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_load_fleet_config_booleans_and_degenerate_master_self_heal(self) -> None:
        cfg_path = self.tmp_path / "fleet.json"

        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "machines": [],
                    "auto_discover_hc": None,
                }
            ),
            encoding="utf-8",
        )
        self.assertTrue(load_fleet_config(config_path=cfg_path, env={}).auto_discover_hc)

        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "machines": [],
                    "auto_discover_hc": False,
                }
            ),
            encoding="utf-8",
        )
        healed = load_fleet_config(config_path=cfg_path, env={})
        self.assertTrue(healed.auto_discover_hc)

        env_disabled = load_fleet_config(
            config_path=cfg_path,
            env={"FACTORY_AUTO_DISCOVER_HC": "0"},
        )
        self.assertFalse(env_disabled.auto_discover_hc)

        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "machines": ["archlinux"],
                    "auto_discover_hc": "false",
                }
            ),
            encoding="utf-8",
        )
        static_master = load_fleet_config(config_path=cfg_path, env={})
        self.assertFalse(static_master.auto_discover_hc)
        self.assertEqual(static_master.machines, ("archlinux",))

        cfg_path.write_text(
            json.dumps(
                {
                    "role": "standalone",
                    "host_name": "laptop",
                    "machines": [],
                    "auto_discover_hc": "no",
                }
            ),
            encoding="utf-8",
        )
        standalone_cfg = load_fleet_config(config_path=cfg_path, env={})
        self.assertFalse(standalone_cfg.auto_discover_hc)

    def test_cli_fleet_init_tri_state_auto_discover_and_validation(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        cfg_path = self.tmp_path / "fleet.json"
        parser = ctl_mod.build_parser()

        with self.assertRaises(ValueError):
            args_bad = parser.parse_args(
                ["fleet", "init", "--role", "master", "--no-auto-discover", "--config", str(cfg_path)]
            )
            ctl_mod.cmd_fleet(args_bad)
        self.assertFalse(cfg_path.exists())

        args_static = parser.parse_args(
            [
                "fleet",
                "init",
                "--role",
                "master",
                "--host-name",
                "bay-claw",
                "--no-auto-discover",
                "--machine",
                "archlinux",
                "--machine",
                "archlinux",
                "--machine",
                " asus-nix ",
                "--config",
                str(cfg_path),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ctl_mod.cmd_fleet(args_static), 0)
        saved_static = load_fleet_config(config_path=cfg_path, env={})
        self.assertFalse(saved_static.auto_discover_hc)
        self.assertEqual(saved_static.machines, ("archlinux", "asus-nix"))

        args_partial = parser.parse_args(
            [
                "fleet",
                "init",
                "--role",
                "master",
                "--poll-timeout",
                "25",
                "--config",
                str(cfg_path),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ctl_mod.cmd_fleet(args_partial), 0)
        preserved = load_fleet_config(config_path=cfg_path, env={})
        self.assertFalse(preserved.auto_discover_hc)
        self.assertEqual(preserved.poll_timeout_s, 25.0)
        self.assertEqual(preserved.machines, ("archlinux", "asus-nix"))

        args_reenable = parser.parse_args(
            [
                "fleet",
                "init",
                "--role",
                "master",
                "--auto-discover",
                "--config",
                str(cfg_path),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ctl_mod.cmd_fleet(args_reenable), 0)
        reenabled = load_fleet_config(config_path=cfg_path, env={})
        self.assertTrue(reenabled.auto_discover_hc)
        self.assertEqual(reenabled.machines, ("archlinux", "asus-nix"))

        promo_path = self.tmp_path / "promo.json"
        save_fleet_config(
            FleetConfig(role="standalone", host_name="bay-claw", auto_discover_hc=False, machines=()),
            config_path=promo_path,
        )
        args_promo = parser.parse_args(
            [
                "fleet",
                "init",
                "--role",
                "master",
                "--host-name",
                "bay-claw",
                "--config",
                str(promo_path),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ctl_mod.cmd_fleet(args_promo), 0)
        promoted = load_fleet_config(config_path=promo_path, env={})
        self.assertEqual(promoted.role, "master")
        self.assertTrue(promoted.auto_discover_hc)

    def test_sync_master_fleet_config_repairs_merges_and_guards(self) -> None:
        missing_path = self.tmp_path / "missing.json"
        master_cfg = FleetConfig(role="master", host_name="bay-claw")
        cfg_out, saved = sync_master_fleet_config(master_cfg, worker_machines=("archlinux",), config_path=missing_path)
        self.assertFalse(saved)
        self.assertFalse(missing_path.exists())
        self.assertEqual(cfg_out, master_cfg)

        worker_path = self.tmp_path / "worker.json"
        save_fleet_config(FleetConfig(role="worker", host_name="archlinux", master="bay-claw"), config_path=worker_path)
        before_worker = worker_path.read_text(encoding="utf-8")
        _, saved_worker = sync_master_fleet_config(master_cfg, worker_machines=("asus-nix",), config_path=worker_path)
        self.assertFalse(saved_worker)
        self.assertEqual(worker_path.read_text(encoding="utf-8"), before_worker)

        empty_role_path = self.tmp_path / "empty-role.json"
        empty_role_path.write_text("{}", encoding="utf-8")
        _, saved_empty = sync_master_fleet_config(master_cfg, worker_machines=("asus-nix",), config_path=empty_role_path)
        self.assertFalse(saved_empty)
        self.assertEqual(empty_role_path.read_text(encoding="utf-8"), "{}")

        created_path = self.tmp_path / "created-master.json"
        rich_master = FleetConfig(
            role="master",
            host_name="bay-claw",
            machines=("offline-w",),
            allow_machines=("offline-w", "archlinux"),
            auto_discover_hc=False,
            poll_timeout_s=22.0,
            max_lanes=6,
        )
        created_cfg, did_create = sync_master_fleet_config(
            rich_master,
            worker_machines=("archlinux",),
            config_path=created_path,
            create_if_missing=True,
        )
        self.assertTrue(did_create)
        self.assertTrue(created_path.is_file())
        self.assertEqual(created_cfg.resolved_host_name(), "bay-claw")
        self.assertEqual(created_cfg.machines, ("offline-w", "archlinux"))
        self.assertEqual(created_cfg.allow_machines, ("offline-w", "archlinux"))
        self.assertEqual(created_cfg.poll_timeout_s, 22.0)
        self.assertEqual(created_cfg.max_lanes, 6)
        self.assertFalse(created_cfg.auto_discover_hc)

        cfg_path = self.tmp_path / "master.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "master": None,
                    "machines": ["offline-worker"],
                    "allow_machines": ["offline-worker", "archlinux"],
                    "auto_discover_hc": False,
                    "poll_timeout_s": 25.0,
                    "max_lanes": 6,
                }
            ),
            encoding="utf-8",
        )
        synced_cfg, did_save = sync_master_fleet_config(
            master_cfg,
            worker_machines=("bay-claw", "archlinux", "blocked-node", "archlinux"),
            config_path=cfg_path,
        )
        self.assertTrue(did_save)
        self.assertEqual(synced_cfg.machines, ("offline-worker", "archlinux"))
        self.assertFalse(synced_cfg.auto_discover_hc)
        self.assertEqual(synced_cfg.poll_timeout_s, 25.0)
        self.assertEqual(synced_cfg.max_lanes, 6)
        self.assertEqual(synced_cfg.resolved_host_name(), "bay-claw")

        mtime_before = cfg_path.stat().st_mtime_ns
        _, did_save_again = sync_master_fleet_config(
            synced_cfg,
            worker_machines=("archlinux",),
            config_path=cfg_path,
        )
        self.assertFalse(did_save_again)
        self.assertEqual(cfg_path.stat().st_mtime_ns, mtime_before)

        degen_path = self.tmp_path / "degen.json"
        degen_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "master": None,
                    "machines": [],
                    "allow_machines": [],
                    "auto_discover_hc": False,
                    "poll_timeout_s": 10.0,
                }
            ),
            encoding="utf-8",
        )
        repaired_cfg, did_repair = sync_master_fleet_config(master_cfg, config_path=degen_path)
        self.assertTrue(did_repair)
        self.assertTrue(repaired_cfg.auto_discover_hc)
        on_disk = json.loads(degen_path.read_text(encoding="utf-8"))
        self.assertTrue(on_disk["auto_discover_hc"])

    def test_resolve_hc_binary_fallback(self) -> None:
        fake_home = self.tmp_path / "home"
        bin_dir = fake_home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        hc_path = bin_dir / "hc"
        hc_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hc_path.chmod(0o755)

        with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/hc"):
            self.assertEqual(resolve_hc_binary("hc"), "hc")

        with (
            mock.patch("lib.fleet.shutil.which", return_value=None),
            mock.patch("lib.fleet.Path.home", return_value=fake_home),
        ):
            self.assertEqual(resolve_hc_binary("hc"), str(hc_path))

    def test_controller_live_reload_and_worker_persistence_across_restart(self) -> None:
        cfg_path = self.tmp_path / "fleet.json"
        save_fleet_config(
            FleetConfig(role="standalone", host_name="bay-claw"),
            config_path=cfg_path,
        )
        db_path = self.tmp_path / "factory.db"
        worker_snap = RemoteHostSnapshot(machine="archlinux", state="connected", ok=True, role="worker")
        non_worker_snap = RemoteHostSnapshot(machine="laptop", state="connected", ok=True, role="standalone")
        offline_snap = RemoteHostSnapshot(machine="offline", state="disconnected", ok=False, role="worker")

        with mock.patch.dict(os.environ, {"FACTORY_FLEET_CONFIG": str(cfg_path)}):
            ctl1 = FactoryController(
                ledger=FactoryLedger(db_path=db_path),
                herdr=HerdrClient(dry_run=True),
                dry_run=False,
            )
            self.assertEqual(ctl1.fleet_config.role, "standalone")

            save_fleet_config(
                FleetConfig(role="master", host_name="bay-claw", auto_discover_hc=True),
                config_path=cfg_path,
            )
            with mock.patch("lib.controller.collect_fleet_snapshots", return_value=[worker_snap, non_worker_snap, offline_snap]):
                snaps = ctl1._poll_fleet_master(force=True)
            self.assertEqual(len(snaps), 3)
            self.assertEqual(ctl1.fleet_config.role, "master")
            self.assertEqual(ctl1.fleet_config.machines, ("archlinux",))

            persisted = load_fleet_config(config_path=cfg_path, env={})
            self.assertEqual(persisted.machines, ("archlinux",))

            ctl2 = FactoryController(
                ledger=FactoryLedger(db_path=db_path),
                herdr=HerdrClient(dry_run=True),
                dry_run=False,
            )
            self.assertEqual(ctl2.fleet_config.machines, ("archlinux",))

    def test_controller_up_repairs_degenerate_master_and_persists_workers(self) -> None:
        cfg_path = self.tmp_path / "fleet.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "machines": [],
                    "auto_discover_hc": False,
                    "poll_timeout_s": 10.0,
                }
            ),
            encoding="utf-8",
        )
        db_path = self.tmp_path / "up.db"
        hq_dir = self.tmp_path / "hq"
        worker_snap = RemoteHostSnapshot(machine="archlinux", state="connected", ok=True, role="worker")

        with mock.patch.dict(os.environ, {"FACTORY_FLEET_CONFIG": str(cfg_path)}):
            herdr = HerdrClient(dry_run=False)
            ctl = FactoryController(
                ledger=FactoryLedger(db_path=db_path),
                herdr=herdr,
                dry_run=False,
            )
            with (
                mock.patch.object(ctl, "_find_existing_hq", side_effect=[(None, None), ("ws-1", "ws-1")]),
                mock.patch.object(herdr, "workspace_create", return_value={"workspace_id": "ws-1", "pane_id": "p1"}),
                mock.patch.object(herdr, "workspace_move", return_value=True),
                mock.patch.object(herdr, "workspace_focus", return_value=True),
                mock.patch.object(herdr, "pane_split", return_value={"pane_id": "p2"}),
                mock.patch.object(herdr, "pane_run", return_value=True),
                mock.patch.object(herdr, "pane_list", return_value=[{"pane_id": "p1"}]),
                mock.patch.object(ctl, "_launch_ceo_in_pane", return_value=(False, [])),
                mock.patch.object(ctl, "_ensure_beads_pane", return_value=(None, None)),
                mock.patch.object(ctl, "_ensure_stats_pane", return_value=None),
                mock.patch("lib.controller.is_watch_running", return_value=True),
                mock.patch("lib.controller.ensure_wiki_hub_synced", return_value={"ok": True}),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[worker_snap]),
            ):
                res_fresh = ctl.up(hq_dir)
                self.assertEqual(res_fresh["action"], "started")

                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertTrue(on_disk["auto_discover_hc"])
                self.assertEqual(on_disk["machines"], ["archlinux"])

                cfg_path.write_text(
                    json.dumps(
                        {
                            "role": "master",
                            "host_name": "bay-claw",
                            "machines": [],
                            "auto_discover_hc": False,
                            "poll_timeout_s": 10.0,
                        }
                    ),
                    encoding="utf-8",
                )
                res_running = ctl.up(hq_dir)
                self.assertEqual(res_running["action"], "already_running")
                on_disk2 = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertTrue(on_disk2["auto_discover_hc"])
                self.assertEqual(on_disk2["machines"], ["archlinux"])

    def test_tick_proactive_repairs_degenerate_master_and_uses_workers(self) -> None:
        cfg_path = self.tmp_path / "fleet.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "role": "master",
                    "host_name": "bay-claw",
                    "machines": [],
                    "auto_discover_hc": False,
                    "poll_timeout_s": 10.0,
                }
            ),
            encoding="utf-8",
        )
        proactive_cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="when_no_workers",
        )
        db_path = self.tmp_path / "proactive.db"
        worker_snap = RemoteHostSnapshot(
            machine="archlinux",
            state="connected",
            ok=True,
            role="worker",
            beads_snapshot={
                "issues": [
                    {
                        "id": "demo-1",
                        "title": "Fix bug",
                        "status": "open",
                        "priority": 1,
                        "issue_type": "bug",
                        "labels": ["factory-auto"],
                        "repo": "demo",
                        "repo_path": "archlinux:/home/linroot/demo",
                    }
                ]
            },
        )
        with mock.patch.dict(os.environ, {"FACTORY_FLEET_CONFIG": str(cfg_path)}):
            ctl = FactoryController(
                ledger=FactoryLedger(db_path=db_path),
                herdr=HerdrClient(dry_run=True),
                dry_run=False,
                proactive_config=proactive_cfg,
            )
            self.assertTrue(ctl.fleet_config.auto_discover_hc)
            with (
                mock.patch("lib.controller.discover_local_bead_repos", return_value=[]),
                mock.patch("lib.controller.collect_local_beads", return_value={"issues": [], "errors": []}),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[worker_snap]),
                mock.patch("lib.controller.sync_fleet_beads", return_value={"summary": {"ok": True}, "offline_machines": []}),
            ):
                res = ctl.tick_proactive(force=True)
            self.assertEqual(res["execution_mode"], "workers")
            self.assertEqual(load_fleet_config(config_path=cfg_path, env={}).machines, ("archlinux",))

    def test_hq_tui_hooks_poll_fleet_reloads_fleet_config(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        cfg_path = self.tmp_path / "fleet.json"
        save_fleet_config(FleetConfig(role="master", host_name="bay-claw", machines=()), config_path=cfg_path)

        parser = ctl_mod.build_parser()
        args = parser.parse_args(["--db", str(self.tmp_path / "tui.db"), "beads-watch"])

        with mock.patch.dict(os.environ, {"FACTORY_FLEET_CONFIG": str(cfg_path)}):
            hooks = ctl_mod._make_hq_tui_hooks(args)
            poll_fn = hooks["fleet_snapshots_fn"]
            self.assertIsNotNone(poll_fn)

            fake_snap = RemoteHostSnapshot(machine="archlinux", state="connected", ok=True, role="worker")
            with mock.patch.object(ctl_mod, "collect_fleet_snapshots", return_value=[fake_snap]) as collect_mock:
                snaps1 = poll_fn()
            self.assertEqual(len(snaps1), 1)
            self.assertEqual(collect_mock.call_args.args[0].machines, ())

            save_fleet_config(FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",)), config_path=cfg_path)
            with mock.patch.object(ctl_mod, "collect_fleet_snapshots", return_value=[fake_snap]) as collect_mock2:
                snaps2 = poll_fn()
            self.assertEqual(len(snaps2), 1)
            self.assertEqual(collect_mock2.call_args.args[0].machines, ("archlinux",))

    def test_hq_role_persistence_and_compaction_hook(self) -> None:
        import importlib.util

        hq_dir = (self.tmp_path / "hq-persist").resolve()
        ledger = FactoryLedger(db_path=hq_dir / "state.db")
        prompts_dir = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory" / "prompts"
        ctl = FactoryController(
            ledger=ledger,
            herdr=HerdrClient(dry_run=True),
            dry_run=True,
            prompts_dir=prompts_dir,
        )
        ctl._write_proactive_settings(hq_dir)
        agents_md = (hq_dir / "AGENTS.md").read_text(encoding="utf-8")
        hooks_cfg = json.loads((hq_dir / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("proactive.md", agents_md)
        self.assertIn("ceo.md", agents_md)
        self.assertIn("hq-role-guard", hooks_cfg)
        self.assertIn("PreInvocation", hooks_cfg["hq-role-guard"])

        hook_path = prompts_dir.parent / "hooks" / "hq_role_guard.py"
        spec = importlib.util.spec_from_file_location("hq_role_guard_mod", hook_path)
        self.assertIsNotNone(spec)
        assert spec and spec.loader
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        (hq_dir / "hq-sessions.json").write_text(
            json.dumps({"ceo": "sess-ceo-1", "proactive": "sess-pro-1"}),
            encoding="utf-8",
        )
        tx = self.tmp_path / "transcript.jsonl"
        tx.write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT"}) + "\n",
            encoding="utf-8",
        )
        art_dir = self.tmp_path / "artifacts"

        # No checkpoint yet -> no injection.
        self.assertEqual(
            hook_mod.handle_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "sess-pro-1",
                    "cwd": str(hq_dir),
                    "transcriptPath": str(tx),
                    "artifactDirectoryPath": str(art_dir),
                },
                prompts_dir=prompts_dir,
            ),
            {},
        )

        # Compact checkpoint appears -> injects recovery message once for step 2.
        with open(tx, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "CHECKPOINT", "content": "# Resuming"}) + "\n")

        # Non-zero invocationNum within same turn -> ignored.
        self.assertEqual(
            hook_mod.handle_hook(
                {
                    "invocationNum": 1,
                    "conversationId": "sess-pro-1",
                    "cwd": str(hq_dir),
                    "transcriptPath": str(tx),
                    "artifactDirectoryPath": str(art_dir),
                },
                prompts_dir=prompts_dir,
            ),
            {},
        )

        res1 = hook_mod.handle_hook(
            {
                "invocationNum": 0,
                "conversationId": "sess-pro-1",
                "cwd": str(hq_dir),
                "transcriptPath": str(tx),
                "artifactDirectoryPath": str(art_dir),
            },
            prompts_dir=prompts_dir,
        )
        injected = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("COMPACTION RECOVERY", injected)
        self.assertIn("proactive.md", injected)

        # Idempotent on subsequent turns until another CHECKPOINT happens.
        self.assertEqual(
            hook_mod.handle_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "sess-pro-1",
                    "cwd": str(hq_dir),
                    "transcriptPath": str(tx),
                    "artifactDirectoryPath": str(art_dir),
                },
                prompts_dir=prompts_dir,
            ),
            {},
        )

    def test_rotate_hq_thresholds_skip_working_and_cold_restart(self) -> None:
        hq_dir = (self.tmp_path / "hq-rot").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        ledger = FactoryLedger(db_path=hq_dir / "state.db")
        agy_home = self.tmp_path / "agy"
        brain_dir = agy_home / "brain"
        for sid, inp, cache_r in (("sess-ceo-old", 2000, 260000), ("sess-pro-old", 1000, 50000)):
            log_path = brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 1, "type": "USER_INPUT", "created_at": "2026-12-10T00:00:00Z"}),
                        json.dumps(
                            {
                                "step_index": 2,
                                "type": "PLANNER_RESPONSE",
                                "input_tokens": inp,
                                "cache_read_tokens": cache_r,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            conv_db = agy_home / "conversations" / f"{sid}.db"
            conv_db.parent.mkdir(parents=True, exist_ok=True)
            conv_db.write_text("", encoding="utf-8")

        (hq_dir / "hq-sessions.json").write_text(
            json.dumps({"ceo": "sess-ceo-old", "proactive": "sess-pro-old"}),
            encoding="utf-8",
        )
        herdr = HerdrClient(dry_run=False)
        prompts_dir = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory" / "prompts"
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            dry_run=False,
            prompts_dir=prompts_dir,
            agy_brain_dir=brain_dir,
            proactive_config=ProactiveConfig(enabled=True),
        )

        now_ms = int(time.time() * 1000)
        workspaces = [
            {"workspace_id": "ws-hq", "name": "factory-hq"},
            {"workspace_id": "ws-pro", "name": "factory-proactive"},
        ]
        agents = [
            {
                "name": "ceo",
                "workspace_id": "ws-hq",
                "pane_id": "p-ceo",
                "agent_status": "done",
                "turn": 15,
                "created_ms": now_ms - 600_000,
                "agent_session": {"kind": "id", "value": "sess-ceo-old"},
            },
            {
                "name": "proactive",
                "workspace_id": "ws-pro",
                "pane_id": "p-pro",
                "agent_status": "working",
                "turn": 200,
                "created_ms": now_ms - 600_000,
                "agent_session": {"kind": "id", "value": "sess-pro-old"},
            },
        ]

        with (
            mock.patch.dict(
                os.environ,
                {
                    "FACTORY_HQ_MAX_CONTEXT_TOKENS": "250000",
                    "FACTORY_HQ_MAX_TURNS": "120",
                    "FACTORY_HQ_MAX_AGE_SECONDS": "43200",
                    "FACTORY_PROACTIVE_KIND": "agy",
                },
            ),
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents),
            mock.patch.object(herdr, "pane_is_shell", return_value=False),
            mock.patch.object(herdr, "stop_pane_agent", return_value=True) as stop_mock,
            mock.patch.object(herdr, "pane_set_label", return_value=True) as label_mock,
            mock.patch.object(herdr, "agent_start") as start_mock,
            mock.patch.object(herdr, "agent_prompt") as prompt_mock,
        ):
            res = ctl.rotate_hq(role="all", if_due=True, reason="auto_threshold")

        by_role = {item["role"]: item for item in res["roles"]}
        self.assertTrue(by_role["ceo"]["rotated"])
        self.assertEqual(by_role["ceo"]["reason"], "context_tokens>=250000")
        self.assertEqual(by_role["ceo"]["old_session_id"], "sess-ceo-old")
        self.assertFalse(by_role["proactive"]["rotated"])
        self.assertEqual(by_role["proactive"]["reason"], "agent_working")

        stop_mock.assert_called_once_with("p-ceo")
        label_mock.assert_called_once_with("p-ceo", "factory.session", "")
        self.assertEqual(start_mock.call_args.args[0], "ceo")
        self.assertNotIn("--resume", start_mock.call_args.kwargs["args"])
        self.assertIn("ceo.md", prompt_mock.call_args.args[1])
        sessions_after = json.loads((hq_dir / "hq-sessions.json").read_text(encoding="utf-8"))
        self.assertNotIn("ceo", sessions_after)
        self.assertEqual(sessions_after["proactive"], "sess-pro-old")
        rot_events = ledger.list_events(kind="hq_agent_rotated")
        self.assertEqual(len(rot_events), 1)
        self.assertEqual(rot_events[0].payload["role"], "ceo")

        # CLI & systemd timer/service file sanity check.
        ctl_mod = _load_factory_ctl_module()
        parsed = ctl_mod.build_parser().parse_args(["rotate-hq", "--role", "proactive", "--if-due", "--force", "--json"])
        self.assertEqual(parsed.role, "proactive")
        self.assertTrue(parsed.if_due)
        self.assertTrue(parsed.force)
        self.assertTrue(parsed.json)

        systemd_dir = Path(__file__).resolve().parents[1] / "factory" / ".config" / "systemd" / "user"
        svc_text = (systemd_dir / "factory-hq-rotate.service").read_text(encoding="utf-8")
        tmr_text = (systemd_dir / "factory-hq-rotate.timer").read_text(encoding="utf-8")
        self.assertIn("factory-ctl rotate-hq", svc_text)
        self.assertIn("--min-tokens 90000", svc_text)
        self.assertIn("OnCalendar=", tmr_text)

    def test_rotate_hq_min_tokens_skips_idle_timer_and_auto_rotation(self) -> None:
        hq_dir = (self.tmp_path / "hq-min-tok").resolve()
        hq_dir.mkdir(parents=True, exist_ok=True)
        ledger = FactoryLedger(db_path=hq_dir / "state.db")
        agy_home = self.tmp_path / "agy-min"
        brain_dir = agy_home / "brain"

        def _write_transcript(sid: str, inp: int | None, cache_r: int | None) -> None:
            log_path = brain_dir / sid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            rows: list[str] = [
                json.dumps({"step_index": 1, "type": "USER_INPUT", "created_at": "2026-12-10T00:00:00Z"}),
            ]
            if inp is not None or cache_r is not None:
                rows.append(
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": inp or 0,
                            "cache_read_tokens": cache_r or 0,
                        }
                    )
                )
            log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

        _write_transcript("sess-ceo-idle", 2000, 30000)  # 32,000 < 90,000
        _write_transcript("sess-pro-empty", None, None)  # unknown (no PLANNER_RESPONSE)
        _write_transcript("sess-ceo-busy", 5000, 90000)  # 95,000 >= 90,000

        (hq_dir / "hq-sessions.json").write_text(
            json.dumps({"ceo": "sess-ceo-idle", "proactive": "sess-pro-empty"}),
            encoding="utf-8",
        )
        herdr = HerdrClient(dry_run=False)
        prompts_dir = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory" / "prompts"
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            dry_run=False,
            prompts_dir=prompts_dir,
            agy_brain_dir=brain_dir,
            proactive_config=ProactiveConfig(enabled=True),
        )

        now_ms = int(time.time() * 1000)
        workspaces = [
            {"workspace_id": "ws-hq", "name": "factory-hq"},
            {"workspace_id": "ws-pro", "name": "factory-proactive"},
        ]
        agents_low = [
            {
                "name": "ceo",
                "workspace_id": "ws-hq",
                "pane_id": "p-ceo",
                "agent_status": "done",
                "turn": 2,
                "created_ms": now_ms - 50_000_000,  # > 12h age, still below min tokens
                "agent_session": {"kind": "id", "value": "sess-ceo-idle"},
            },
            {
                "name": "proactive",
                "workspace_id": "ws-pro",
                "pane_id": "p-pro",
                "agent_status": "done",
                "turn": 1,
                "created_ms": now_ms - 50_000_000,
                "agent_session": {"kind": "id", "value": "sess-pro-empty"},
            },
        ]

        with (
            mock.patch.dict(os.environ, {"FACTORY_PROACTIVE_KIND": "agy"}),
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_low),
            mock.patch.object(herdr, "pane_is_shell", return_value=False),
            mock.patch.object(herdr, "stop_pane_agent", return_value=True) as stop_mock,
            mock.patch.object(herdr, "pane_set_label", return_value=True),
            mock.patch.object(herdr, "agent_start") as start_mock,
            mock.patch.object(herdr, "agent_prompt"),
        ):
            # Scheduled timer skips both when < 90,000 or unknown.
            res_timer = ctl.rotate_hq(role="all", min_context_tokens=90_000, reason="scheduled_timer")
            by_role = {r["role"]: r for r in res_timer["roles"]}
            self.assertFalse(by_role["ceo"]["rotated"])
            self.assertEqual(by_role["ceo"]["reason"], "context_tokens<90000")
            self.assertFalse(by_role["proactive"]["rotated"])
            self.assertEqual(by_role["proactive"]["reason"], "context_tokens_unknown")
            self.assertEqual(res_timer["rotated_count"], 0)

            # Auto-rotation (if_due) also skips despite age >= 12h when < 90,000.
            res_due = ctl.rotate_hq(role="all", if_due=True, reason="auto_threshold")
            self.assertEqual(res_due["rotated_count"], 0)
            stop_mock.assert_not_called()
            start_mock.assert_not_called()

            # Manual rotate-hq without min-tokens still rotates immediately.
            res_manual = ctl.rotate_hq(role="ceo", reason="manual")
            self.assertEqual(res_manual["rotated_count"], 1)
            self.assertTrue(res_manual["roles"][0]["rotated"])
            stop_mock.assert_called_once_with("p-ceo")

        # When context_tokens >= 90,000, scheduled_timer rotates.
        ctl._singleton_last_prompt_at.clear()
        agents_busy = [
            {
                "name": "ceo",
                "workspace_id": "ws-hq",
                "pane_id": "p-ceo",
                "agent_status": "done",
                "turn": 20,
                "created_ms": now_ms - 600_000,
                "agent_session": {"kind": "id", "value": "sess-ceo-busy"},
            },
        ]
        with (
            mock.patch.dict(os.environ, {"FACTORY_PROACTIVE_KIND": "agy"}),
            mock.patch.object(herdr, "workspace_list", return_value=workspaces),
            mock.patch.object(herdr, "agent_list", return_value=agents_busy),
            mock.patch.object(herdr, "pane_is_shell", return_value=False),
            mock.patch.object(herdr, "stop_pane_agent", return_value=True) as stop_busy,
            mock.patch.object(herdr, "pane_set_label", return_value=True),
            mock.patch.object(herdr, "agent_start"),
            mock.patch.object(herdr, "agent_prompt"),
        ):
            res_busy = ctl.rotate_hq(role="ceo", reason="scheduled_timer")
            self.assertEqual(res_busy["rotated_count"], 1)
            self.assertEqual(res_busy["roles"][0]["reason"], "scheduled_timer")
            stop_busy.assert_called_once_with("p-ceo")

        ctl_mod = _load_factory_ctl_module()
        parsed = ctl_mod.build_parser().parse_args(["rotate-hq", "--role", "all", "--min-tokens", "90000", "--json"])
        self.assertEqual(parsed.min_tokens, 90000)

    def test_honcho_capability_probes_and_strict_flag(self) -> None:
        from lib.capabilities import has_honcho_api_key, has_honcho_plugin

        plugin_dir = self.tmp_path / "honcho-plugin"
        self.assertFalse(has_honcho_plugin(plugin_dir=plugin_dir))
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "mcp_server.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (plugin_dir / "mcp_config.json").write_text("{}", encoding="utf-8")
        self.assertTrue(has_honcho_plugin(plugin_dir=plugin_dir))

        good_env = self.tmp_path / "good.env"
        good_env.write_text("HONCHO_API_KEY=tok-valid\n", encoding="utf-8")
        os.chmod(good_env, 0o600)

        bad_env = self.tmp_path / "bad.env"
        bad_env.write_text("HONCHO_API_KEY=tok-bad\n", encoding="utf-8")
        os.chmod(bad_env, 0o644)

        placeholder_env = self.tmp_path / "placeholder.env"
        placeholder_env.write_text("HONCHO_API_KEY=<YOUR_API_KEY>\n", encoding="utf-8")
        os.chmod(placeholder_env, 0o600)

        missing_cfg = self.tmp_path / "missing-honcho.json"
        self.assertFalse(has_honcho_api_key(env={}, env_files=(bad_env, placeholder_env), config_path=missing_cfg))
        self.assertTrue(has_honcho_api_key(env={}, env_files=(bad_env, good_env), config_path=missing_cfg))
        self.assertTrue(has_honcho_api_key(env={"HONCHO_API_KEY": "tok-env"}, env_files=(), config_path=missing_cfg))

        honcho_cfg = self.tmp_path / "honcho.json"
        honcho_cfg.write_text(json.dumps({"hosts": {"agy": {"apiKey": "tok-cfg"}}}), encoding="utf-8")
        os.chmod(honcho_cfg, 0o600)
        self.assertTrue(has_honcho_api_key(env={}, env_files=(), config_path=honcho_cfg))

        strict_blocked = probe_host_capabilities(
            host_name="bay-claw",
            env={"FORGEJO_TOKEN": "tok-test"},
            which_fn=lambda tool: f"/usr/bin/{tool}",
            hc_probe_fn=lambda _bin: True,
            ram_gb_fn=lambda: 8.5,
            disk_gb_fn=lambda _p: 45.0,
            kube_contexts_fn=lambda: ("bay",),
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
            honcho_plugin_fn=lambda: False,
            honcho_key_fn=lambda: False,
            require_honcho=True,
        )
        self.assertFalse(strict_blocked.capable)
        self.assertFalse(strict_blocked.honcho_plugin_present)
        self.assertFalse(strict_blocked.honcho_key_present)
        self.assertIn("missing_honcho_plugin", strict_blocked.reasons)
        self.assertIn("missing_honcho_api_key", strict_blocked.reasons)
        rendered = format_capabilities_text(strict_blocked, [])
        self.assertIn("honcho_plugin=no", rendered)
        self.assertIn("honcho_key=no", rendered)

    def test_semgrep_socks_preflight_and_manual_decision_snooze_in_labeled_mode(self) -> None:
        from lib.capabilities import probe_semgrep_socks_support

        # No SOCKS proxy configured -> True even if binary missing pysocks.
        self.assertTrue(probe_semgrep_socks_support(env={}, which_fn=lambda _t: "/usr/bin/semgrep"))
        # SOCKS proxy active and run_fn fails -> False -> kube-lvl47 repo capability blocked.
        self.assertFalse(
            probe_semgrep_socks_support(
                env={"ALL_PROXY": "socks5h://127.0.0.1:1080"},
                which_fn=lambda _t: "/usr/bin/semgrep",
                run_fn=lambda _cmd, _t: subprocess.CompletedProcess([], 1, stdout="", stderr="No module named socks"),
            )
        )
        self.assertTrue(
            probe_semgrep_socks_support(
                env={"ALL_PROXY": "socks5h://127.0.0.1:1080"},
                which_fn=lambda _t: "/usr/bin/semgrep",
                run_fn=lambda _cmd, _t: subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            )
        )

        host_bad_socks = probe_host_capabilities(
            host_name="bay-claw",
            env={"FORGEJO_TOKEN": "tok-test"},
            which_fn=lambda tool: f"/usr/bin/{tool}",
            hc_probe_fn=lambda _bin: True,
            ram_gb_fn=lambda: 8.5,
            disk_gb_fn=lambda _p: 45.0,
            kube_contexts_fn=lambda: ("bay",),
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
            semgrep_socks_probe_fn=lambda: False,
        )
        self.assertFalse(host_bad_socks.semgrep_socks_ok)
        self.assertIn("semgrep_socks=missing_pysocks", format_capabilities_text(host_bad_socks, []))

        kube_repo = self.tmp_path / "kube-lvl47"
        kube_repo.mkdir(parents=True, exist_ok=True)
        for git_args in (
            ["init", "-b", "main"],
            ["config", "user.name", "linroot"],
            ["config", "user.email", "nevalions@gmail.com"],
        ):
            subprocess.run(["git", *git_args], cwd=str(kube_repo), check=True, capture_output=True)
        (kube_repo / ".beads").mkdir(parents=True, exist_ok=True)
        (kube_repo / "README.md").write_text("kube\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(kube_repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(kube_repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://forgejo.example/linroot/kube-lvl47.git"],
            cwd=str(kube_repo),
            check=True,
            capture_output=True,
        )
        repo_cap = check_repo_capability(kube_repo, host_bad_socks)
        self.assertFalse(repo_cap.capable)
        self.assertIn("missing_semgrep_pysocks", repo_cap.reasons)

        # propose_and_labeled mode must honor manual_decision snoozes even on auto-factory labeled beads.
        cfg = ProactiveConfig(mode="propose_and_labeled", allow_repos=("kube-lvl47",), max_auto_lanes=2)
        cands = [
            ProactiveCandidate(
                issue_id="kube-50xg",
                title="Parked prerequisite",
                priority=1,
                status="open",
                repo="kube-lvl47",
                repo_path=str(kube_repo),
                labels=("auto-factory",),
            ),
        ]
        triage = [
            ProactiveTriageRecord(
                dedupe_key="kube-lvl47:kube-50xg",
                issue_id="kube-50xg",
                repo="kube-lvl47",
                machine="",
                verdict="manual_decision",
                reason="Prerequisite parked",
                evidence="parked:kube-lvl47-kube-50xg",
                bead_updated_at="",
                triaged_at=1000.0,
                snooze_until=2000.0,
            )
        ]
        plan = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            recent_events=[],
            triage_records=triage,
            now=1500.0,
        )
        self.assertEqual(plan.spawn_actions, ())

    def test_proactive_skips_terminal_lanes_and_cools_down_spawn_failures(self) -> None:
        from lib.ledger import LaneRecord

        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            allow_repos=("kube-lvl47", "xls-bridge"),
            max_auto_lanes=2,
            cooldown_seconds=3600.0,
        )
        c_cancelled = ProactiveCandidate(
            issue_id="xlsb-bl9",
            title="Previously cancelled prerequisite",
            priority=1,
            status="open",
            repo="xls-bridge",
            repo_path="/home/linroot/code/xls-bridge",
            labels=("auto-factory",),
        )
        c_fresh = ProactiveCandidate(
            issue_id="kube-fresh1",
            title="Fresh auto-factory work",
            priority=2,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            labels=("auto-factory",),
        )
        cancelled_lane = LaneRecord(
            lane_id="xls-bridge-xlsb-bl9",
            issue_id="xlsb-bl9",
            repo_root="/home/linroot/code/xls-bridge",
            repo_name="xls-bridge",
            worktree_path="/tmp/wt-xlsb-bl9",
            branch="factory/xlsb-bl9",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage="plan",
            status="CANCELLED",
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary="Prerequisite parked",
            failure_category="prerequisite_parked",
            created_at=100.0,
            updated_at=200.0,
            completed_at=200.0,
        )
        expired_triage = [
            ProactiveTriageRecord(
                dedupe_key="xls-bridge:xlsb-bl9",
                issue_id="xlsb-bl9",
                repo="xls-bridge",
                machine="",
                verdict="easy_fix",
                reason="Re-triaged after snooze",
                evidence="xlsb-bl9",
                bead_updated_at="",
                triaged_at=300.0,
                snooze_until=400.0,
            ),
        ]

        plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_cancelled, c_fresh],
            lanes=[cancelled_lane],
            triage_records=expired_triage,
            now=500.0,
        )
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["kube-fresh1"])
        self.assertEqual(plan.proposals, ())

        # Spawn failures record proactive_spawn_failed and cool down on subsequent ticks.
        ledger = FactoryLedger(db_path=self.tmp_path / "spawn-fail-cooldown.db")
        fail_plan = evaluate_proactive_tick(cfg, candidates=[c_fresh], lanes=[], now=500.0)
        res = execute_proactive_plan(
            fail_plan,
            ledger=ledger,
            spawn_local_fn=lambda _rp, _iid: (_ for _ in ()).throw(RuntimeError("boom")),
            now=500.0,
        )
        self.assertEqual(len(res["errors"]), 1)
        fail_events = ledger.list_events(kind="proactive_spawn_failed")
        self.assertEqual(len(fail_events), 1)

        plan_after = evaluate_proactive_tick(
            cfg,
            candidates=[c_fresh],
            lanes=[],
            recent_events=ledger.list_events(),
            now=500.0,
        )
        self.assertEqual(plan_after.spawn_actions, ())

    def test_proactive_prompt_and_settings_kube_watch_verify_and_secret_deny(self) -> None:
        import re

        prompt_text = (FACTORY_CFG_DIR / "prompts" / "proactive.md").read_text(encoding="utf-8")
        for token in (
            "kube-watch verify",
            "factory-ctl kube-watch verify <issue_id> --json",
            "Alertmanager / `kube-watch` Bead Live Verification",
            "NEVER pass `--auto-close` inside subagents",
        ):
            self.assertIn(token, prompt_text)

        ledger = FactoryLedger(db_path=self.tmp_path / "kw-verify-settings.db")
        ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)
        hq_dir = self.tmp_path / "hq-kw"
        hq_dir.mkdir()
        settings = json.loads(ctl._write_proactive_settings(hq_dir).read_text(encoding="utf-8"))
        allow = settings["permissions"]["allow"]
        deny = settings["permissions"]["deny"]

        self.assertIn("command(factory-ctl kube-watch)", allow)
        on_patterns = [
            re.compile(r[len("command(regex:") : -1])
            for r in allow
            if r.startswith("command(regex:") and "kube-watch" in r
        ]
        self.assertTrue(
            any(p.match("factory-ctl --on bay-claw kube-watch verify kube-123 --json") for p in on_patterns)
        )

        def _denied(cmd: str) -> bool:
            for r in deny:
                if r.startswith("command(regex:") and r.endswith(")"):
                    if re.search(r[len("command(regex:") : -1], cmd):
                        return True
                elif r.startswith("command(") and r.endswith(")"):
                    prefix = r[len("command(") : -1]
                    if cmd == prefix or cmd.startswith(f"{prefix} "):
                        return True
            return False

        for blocked in (
            "kubectl get secret",
            "kubectl --context bay -n default get secrets",
            "kubectl --context bay get pods,secrets",
            "kubectl --context bay describe secret/foo",
            "kubectl --context bay get --raw /api/v1/namespaces/default/secrets",
            "kubectl --context bay get -n default secret",
            "kubectl --context bay get -A secrets",
            "kubectl --context bay get --raw=/api/v1/namespaces/default/secrets",
            "kubectl --context bay -n default get --raw /api/v1/namespaces/default/secrets",
            "kubectl --context bay get secret.v1.core",
        ):
            self.assertTrue(_denied(blocked), f"expected secret command to be denied: {blocked}")

        self.assertFalse(
            _denied(
                "kubectl --context bay --request-timeout=10s get --raw /api/v1/namespaces/monitoring/services/http:kube-prometheus-stack-alertmanager:9093/proxy/api/v2/alerts?active=true&silenced=false&inhibited=false"
            )
        )


class TestProactiveRepoToggleAndPriority(unittest.TestCase):
    def test_repo_priority_p0_first_then_ranked_repos_then_p1_to_p4(self) -> None:
        from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick

        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            allow_repos=(),
            disabled_repos=("paused-repo",),
            repo_priority=("kube-lvl47", "dotfiles"),
            max_auto_lanes=10,
        )
        cands = [
            ProactiveCandidate(issue_id="p-p0", title="Paused P0", priority=0, status="open", repo="paused-repo", repo_path="/r/paused-repo", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="other-p0", title="Other P0", priority=0, status="open", repo="other", repo_path="/r/other", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="dot-p0", title="Dotfiles P0", priority=0, status="open", repo="dotfiles", repo_path="/r/dotfiles", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="kube-p0", title="Kube P0", priority=0, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="other-p1", title="Other P1", priority=1, status="open", repo="other", repo_path="/r/other", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="dot-p1", title="Dotfiles P1", priority=1, status="open", repo="dotfiles", repo_path="/r/dotfiles", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="kube-p3", title="Kube P3", priority=3, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="kube-p2", title="Kube P2", priority=2, status="open", repo="kube-lvl47", repo_path="/r/kube-lvl47", labels=("auto-factory",)),
            ProactiveCandidate(issue_id="alpha-p2", title="Alpha P2", priority=2, status="open", repo="alpha", repo_path="/r/alpha", labels=("auto-factory",)),
        ]
        plan = evaluate_proactive_tick(cfg, candidates=cands, lanes=[], now=1000.0)
        spawned_ids = [c.issue_id for c in plan.spawn_actions]
        self.assertEqual(
            spawned_ids,
            [
                "kube-p0",
                "dot-p0",
                "other-p0",
                "kube-p2",
                "kube-p3",
                "dot-p1",
                "other-p1",
                "alpha-p2",
            ],
        )
        self.assertNotIn("p-p0", spawned_ids)

    def test_disabled_repo_blocks_release_ci_failed_autospawn(self) -> None:
        from lib.ledger import ReleaseRecord
        from lib.proactive import ProactiveConfig, evaluate_proactive_tick

        rel = ReleaseRecord(
            release_id="rel-dis",
            lane_id="l1",
            issue_id="i1",
            repo_root="/r/paused-repo",
            repo_name="paused-repo",
            repo_slug="me/paused-repo",
            base_branch="main",
            commit_sha="abcdef1234567890",
            pr_number=None,
            pr_url=None,
            tag=None,
            status="ci_failed",
            ci_state="failure",
            ci_checks={"test": "failure"},
            failed_checks=["test"],
            risk_flags=[],
            stages=[],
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
            error_summary="test failed",
            created_at=900.0,
            updated_at=950.0,
            completed_at=None,
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            disabled_repos=("paused-repo",),
            max_auto_lanes=2,
        )
        plan = evaluate_proactive_tick(cfg, candidates=[], lanes=[], releases=[rel], now=1000.0)
        self.assertEqual(len(plan.release_alerts), 1)
        self.assertFalse(plan.release_alerts[0]["can_auto_spawn"])
        self.assertFalse(plan.release_alerts[0]["can_label_auto_factory"])
        self.assertEqual(plan.release_alerts[0]["auto_spawn_block_reason"], "repo_disabled")

    def test_update_proactive_repo_policy_toggle_and_priority_mutations(self) -> None:
        from lib.proactive import ProactiveConfig, is_repo_autospawn_enabled, update_proactive_repo_policy

        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled")
        self.assertTrue(is_repo_autospawn_enabled(cfg, "dotfiles"))

        # Opt-out toggle off & back on.
        cfg = update_proactive_repo_policy(cfg, toggle=("dotfiles",))
        self.assertEqual(cfg.disabled_repos, ("dotfiles",))
        self.assertFalse(is_repo_autospawn_enabled(cfg, "dotfiles"))
        self.assertTrue(is_repo_autospawn_enabled(cfg, "kube-lvl47"))

        cfg = update_proactive_repo_policy(cfg, toggle=("dotfiles",))
        self.assertEqual(cfg.disabled_repos, ())
        self.assertTrue(is_repo_autospawn_enabled(cfg, "dotfiles"))

        # Explicit allowlist edge case: toggling off the sole allowed repo must NOT enable other repos.
        allow_cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=("only-one",))
        allow_cfg = update_proactive_repo_policy(allow_cfg, toggle=("only-one",))
        self.assertFalse(is_repo_autospawn_enabled(allow_cfg, "only-one"))
        self.assertFalse(is_repo_autospawn_enabled(allow_cfg, "unlisted-repo"))
        allow_cfg = update_proactive_repo_policy(allow_cfg, toggle=("unlisted-repo",))
        self.assertTrue(is_repo_autospawn_enabled(allow_cfg, "unlisted-repo"))
        self.assertFalse(is_repo_autospawn_enabled(allow_cfg, "only-one"))

        # Priority movements: up promotes unranked, top pins #1, down swaps then clears last.
        p = update_proactive_repo_policy(cfg, move_repo="dotfiles", move_direction="up")
        self.assertEqual(p.repo_priority, ("dotfiles",))
        p = update_proactive_repo_policy(p, move_repo="kube-lvl47", move_direction="up")
        self.assertEqual(p.repo_priority, ("dotfiles", "kube-lvl47"))
        p = update_proactive_repo_policy(p, move_repo="kube-lvl47", move_direction="top")
        self.assertEqual(p.repo_priority, ("kube-lvl47", "dotfiles"))
        p = update_proactive_repo_policy(p, move_repo="kube-lvl47", move_direction="down")
        self.assertEqual(p.repo_priority, ("dotfiles", "kube-lvl47"))
        p = update_proactive_repo_policy(p, move_repo="kube-lvl47", move_direction="down")
        self.assertEqual(p.repo_priority, ("dotfiles",))
        p = update_proactive_repo_policy(p, move_repo="ansible", move_rank=1)
        self.assertEqual(p.repo_priority, ("ansible", "dotfiles"))
        p = update_proactive_repo_policy(p, reset_priority=True)
        self.assertEqual(p.repo_priority, ())

    def test_cli_proactive_repos_commands_and_init_preservation(self) -> None:
        from lib.proactive import load_proactive_config

        ctl_mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "proactive.json"
            db_path = Path(tmp) / "state.db"

            def _run(argv: list[str]) -> str:
                buf = io.StringIO()
                args = ctl_mod.build_parser().parse_args(argv)
                with contextlib.redirect_stdout(buf):
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                return buf.getvalue()

            _run(["proactive", "init", "--config", str(cfg_path), "--mode", "propose_and_labeled"])
            _run(["proactive", "repos", "disable", "dotfiles", "--config", str(cfg_path), "--json"])
            _run(["proactive", "repos", "prioritize", "kube-lvl47", "--top", "--config", str(cfg_path), "--json"])
            _run(["proactive", "repos", "prioritize", "ansible", "--up", "--config", str(cfg_path), "--json"])

            loaded = load_proactive_config(config_path=cfg_path)
            self.assertEqual(loaded.disabled_repos, ("dotfiles",))
            self.assertEqual(loaded.repo_priority, ("kube-lvl47", "ansible"))

            # Re-running proactive init without --disable-repo / --repo-priority preserves them.
            _run(["proactive", "init", "--config", str(cfg_path), "--max-auto-lanes", "4"])
            preserved = load_proactive_config(config_path=cfg_path)
            self.assertEqual(preserved.disabled_repos, ("dotfiles",))
            self.assertEqual(preserved.repo_priority, ("kube-lvl47", "ansible"))
            self.assertEqual(preserved.max_auto_lanes, 4)

            # Toggle dotfiles back ON and list JSON.
            _run(["proactive", "repos", "toggle", "dotfiles", "--config", str(cfg_path), "--json"])
            out = _run(["--db", str(db_path), "proactive", "repos", "list", "--local", "--json", "--config", str(cfg_path)])
            data = json.loads(out)
            by_repo = {r["repo"]: r for r in data["repos"]}
            self.assertEqual(by_repo["kube-lvl47"]["priority_rank"], 1)
            self.assertEqual(by_repo["ansible"]["priority_rank"], 2)
            self.assertTrue(by_repo["kube-lvl47"]["enabled"])
            self.assertEqual(data["config"]["disabled_repos"], [])

            # Reset priority clears repo_priority.
            _run(["proactive", "repos", "set-priority", "--clear", "--config", str(cfg_path), "--json"])
            self.assertEqual(load_proactive_config(config_path=cfg_path).repo_priority, ())

    def test_auto_spawn_empty_allowlist_warning_and_repos_list(self) -> None:
        from lib.proactive import (
            ProactiveConfig,
            auto_spawn_empty_allowlist_warning,
            build_autospawn_repos,
            is_repo_autospawn_enabled,
            save_proactive_config,
        )

        cfg_master_only = ProactiveConfig(
            enabled=True,
            mode="auto_spawn",
            allow_repos=(),
            master_allow_repos=("dotfiles",),
        )
        self.assertFalse(is_repo_autospawn_enabled(cfg_master_only, "dotfiles", for_master_local=False))
        self.assertTrue(is_repo_autospawn_enabled(cfg_master_only, "dotfiles", for_master_local=True))
        self.assertFalse(is_repo_autospawn_enabled(cfg_master_only, "ansible", for_master_local=False))
        self.assertFalse(is_repo_autospawn_enabled(cfg_master_only, "ansible", for_master_local=True))

        rows = {r["repo"]: r for r in build_autospawn_repos(cfg_master_only, extra_repos=("ansible",))}
        self.assertFalse(rows["dotfiles"]["enabled"])
        self.assertTrue(rows["dotfiles"]["master_enabled"])
        self.assertFalse(rows["ansible"]["enabled"])
        self.assertFalse(rows["ansible"]["master_enabled"])

        warn_master = auto_spawn_empty_allowlist_warning(cfg_master_only)
        self.assertIsNotNone(warn_master)
        assert warn_master is not None
        self.assertIn("strict fail-closed allowlist", warn_master)
        self.assertIn("master_allow_repos (1 repo(s))", warn_master)
        self.assertIn("propose_and_labeled", warn_master)

        warn_all_off = auto_spawn_empty_allowlist_warning(ProactiveConfig(enabled=True, mode="auto_spawn", allow_repos=()))
        self.assertIsNotNone(warn_all_off)
        assert warn_all_off is not None
        self.assertIn("both empty", warn_all_off)

        self.assertIsNone(auto_spawn_empty_allowlist_warning(ProactiveConfig(enabled=True, mode="auto_spawn", allow_repos=("dotfiles",))))
        self.assertIsNone(auto_spawn_empty_allowlist_warning(ProactiveConfig(enabled=True, mode="propose_and_labeled", allow_repos=())))

        ctl_mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "proactive.json"
            db_path = Path(tmp) / "state.db"
            save_proactive_config(cfg_master_only, config_path=cfg_path)

            out_buf = io.StringIO()
            args_human = ctl_mod.build_parser().parse_args(
                ["--db", str(db_path), "proactive", "repos", "list", "--local", "--config", str(cfg_path)]
            )
            with mock.patch.object(ctl_mod, "collect_local_beads", return_value={"issues": [{"repo": "ansible", "status": "open", "priority": 2}]}), contextlib.redirect_stdout(out_buf):
                self.assertEqual(args_human.func(args_human), 0)
            human_text = out_buf.getvalue()
            self.assertIn("WARNING:", human_text)
            self.assertIn("master_allow_repos (1 repo(s))", human_text)
            self.assertIn("[master only]", human_text)

            json_buf = io.StringIO()
            args_json = ctl_mod.build_parser().parse_args(
                ["--db", str(db_path), "proactive", "repos", "list", "--local", "--json", "--config", str(cfg_path)]
            )
            with mock.patch.object(ctl_mod, "collect_local_beads", return_value={"issues": [{"repo": "ansible", "status": "open", "priority": 2}]}), contextlib.redirect_stdout(json_buf):
                self.assertEqual(args_json.func(args_json), 0)
            payload = json.loads(json_buf.getvalue())
            self.assertEqual(len(payload["warnings"]), 1)
            by_repo = {r["repo"]: r for r in payload["repos"]}
            self.assertFalse(by_repo["dotfiles"]["enabled"])
            self.assertTrue(by_repo["dotfiles"]["master_enabled"])
            self.assertFalse(by_repo["ansible"]["enabled"])
            self.assertFalse(by_repo["ansible"]["master_enabled"])

    def test_auto_spawn_mode_switch_guardrail_cli(self) -> None:
        from lib.proactive import ProactiveConfig, load_proactive_config, save_proactive_config

        ctl_mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "proactive.json"
            base_cfg = ProactiveConfig(
                enabled=True,
                mode="propose_and_labeled",
                allow_repos=(),
                master_allow_repos=("dotfiles",),
                disabled_repos=("legacy",),
                repo_priority=("kube-lvl47",),
                auto_spawn_work=True,
                worker_auto_lanes={"archlinux": 3},
                max_auto_lanes=2,
            )
            save_proactive_config(base_cfg, config_path=cfg_path)
            before_raw = cfg_path.read_text(encoding="utf-8")

            def _run(argv: list[str]) -> tuple[str, str]:
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                args = ctl_mod.build_parser().parse_args(argv)
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                return out_buf.getvalue(), err_buf.getvalue()

            args_init_block = ctl_mod.build_parser().parse_args(["proactive", "init", "--config", str(cfg_path), "--mode", "auto_spawn"])
            with self.assertRaisesRegex(ValueError, "empty allow_repos"):
                args_init_block.func(args_init_block)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), before_raw)

            args_cfg_block = ctl_mod.build_parser().parse_args(["config", "proactive", "--proactive-config", str(cfg_path), "--mode", "auto_spawn"])
            with self.assertRaisesRegex(ValueError, "empty allow_repos"):
                args_cfg_block.func(args_cfg_block)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), before_raw)

            out_init_allow, err_init_allow = _run(
                ["proactive", "init", "--config", str(cfg_path), "--mode", "auto_spawn", "--allow-empty-allowlist"]
            )
            self.assertIn("WARNING:", err_init_allow)
            init_payload = json.loads(out_init_allow)
            self.assertEqual(len(init_payload["warnings"]), 1)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.mode, "auto_spawn")
            self.assertEqual(loaded.master_allow_repos, ("dotfiles",))
            self.assertEqual(loaded.disabled_repos, ("legacy",))
            self.assertEqual(loaded.repo_priority, ("kube-lvl47",))
            self.assertTrue(loaded.auto_spawn_work)
            self.assertEqual(loaded.worker_auto_lanes, {"archlinux": 3})

            out_init_update, err_init_update = _run(["proactive", "init", "--config", str(cfg_path), "--max-auto-lanes", "5"])
            self.assertIn("WARNING:", err_init_update)
            self.assertEqual(len(json.loads(out_init_update)["warnings"]), 1)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.max_auto_lanes, 5)
            self.assertEqual(loaded.master_allow_repos, ("dotfiles",))
            self.assertEqual(loaded.worker_auto_lanes, {"archlinux": 3})

            out_cfg_update, err_cfg_update = _run(["config", "proactive", "--proactive-config", str(cfg_path), "--max-auto-lanes", "4"])
            self.assertIn("WARNING:", err_cfg_update)
            self.assertIn("WARNING:", out_cfg_update)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.max_auto_lanes, 4)
            self.assertEqual(loaded.master_allow_repos, ("dotfiles",))

            save_proactive_config(base_cfg, config_path=cfg_path)
            out_cfg_ack, err_cfg_ack = _run(
                ["config", "proactive", "--proactive-config", str(cfg_path), "--mode", "auto_spawn", "--allow-empty-allowlist", "--json"]
            )
            self.assertIn("WARNING:", err_cfg_ack)
            self.assertEqual(len(json.loads(out_cfg_ack)["warnings"]), 1)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.mode, "auto_spawn")
            self.assertEqual(loaded.master_allow_repos, ("dotfiles",))
            self.assertEqual(loaded.disabled_repos, ("legacy",))
            self.assertEqual(loaded.repo_priority, ("kube-lvl47",))
            self.assertTrue(loaded.auto_spawn_work)
            self.assertEqual(loaded.worker_auto_lanes, {"archlinux": 3})

            save_proactive_config(base_cfg, config_path=cfg_path)
            out_init_ok, err_init_ok = _run(["proactive", "init", "--config", str(cfg_path), "--mode", "auto_spawn", "--allow-repo", "dotfiles"])
            self.assertEqual(err_init_ok, "")
            self.assertEqual(json.loads(out_init_ok)["warnings"], [])
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertEqual(loaded.mode, "auto_spawn")
            self.assertEqual(loaded.allow_repos, ("dotfiles",))
            self.assertEqual(loaded.master_allow_repos, ("dotfiles",))
            self.assertEqual(loaded.disabled_repos, ("legacy",))
            self.assertEqual(loaded.worker_auto_lanes, {"archlinux": 3})

            out_cfg_ok, err_cfg_ok = _run(["config", "proactive", "--proactive-config", str(cfg_path), "--mode", "auto_spawn", "--json"])
            self.assertEqual(err_cfg_ok, "")
            self.assertEqual(json.loads(out_cfg_ok)["warnings"], [])

    def test_per_host_auto_lanes_and_work_lanes_enforcement(self) -> None:
        from dataclasses import replace
        from lib.ledger import ProactiveTriageRecord
        from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick

        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=6,
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            master_max_work_lanes=1,
            worker_max_auto_lanes=1,
            worker_auto_lanes={"archlinux": 2, "asus-nix": 1},
            worker_work_lanes={"archlinux": 1, "asus-nix": 0},
            auto_spawn_work=True,
            auto_spawn_work_max_priority=2,
        )
        cands = [
            # Work beads on archlinux (work cap = 1, so only 1 should spawn on archlinux)
            ProactiveCandidate(issue_id="a-w1", title="Arch work 1", priority=1, status="open", repo="archlinux/r1", repo_path="archlinux:/r/r1", machine="archlinux"),
            ProactiveCandidate(issue_id="a-w2", title="Arch work 2", priority=1, status="open", repo="archlinux/r1", repo_path="archlinux:/r/r1", machine="archlinux"),
            # Easy fix on archlinux (fills 2nd auto slot because auto_lanes=2)
            ProactiveCandidate(issue_id="a-ef1", title="Arch easy fix", priority=2, status="open", repo="archlinux/r1", repo_path="archlinux:/r/r1", machine="archlinux", labels=("auto-factory",)),
            # Work bead on asus-nix (work cap = 0 -> blocked)
            ProactiveCandidate(issue_id="x-w1", title="Asus work 1", priority=1, status="open", repo="asus-nix/r2", repo_path="asus-nix:/r/r2", machine="asus-nix"),
            # Easy fix on asus-nix (auto cap = 1 -> allowed)
            ProactiveCandidate(issue_id="x-ef1", title="Asus easy fix", priority=2, status="open", repo="asus-nix/r2", repo_path="asus-nix:/r/r2", machine="asus-nix", labels=("auto-factory",)),
            # Work beads on Master HQ local (master_max_work_lanes = 1 -> only 1 work bead spawns)
            ProactiveCandidate(issue_id="m-w1", title="Master work 1", priority=1, status="open", repo="dotfiles", repo_path="/r/dotfiles", machine=""),
            ProactiveCandidate(issue_id="m-w2", title="Master work 2", priority=1, status="open", repo="dotfiles", repo_path="/r/dotfiles", machine=""),
        ]
        triages = [
            ProactiveTriageRecord(dedupe_key=f"r1:{iid}", issue_id=iid, repo="r1", machine="archlinux", verdict="work", reason="ok", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=9999.0)
            for iid in ("a-w1", "a-w2")
        ] + [
            ProactiveTriageRecord(dedupe_key="r2:x-w1", issue_id="x-w1", repo="r2", machine="asus-nix", verdict="work", reason="ok", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=9999.0),
            ProactiveTriageRecord(dedupe_key="dotfiles:m-w1", issue_id="m-w1", repo="dotfiles", machine="", verdict="work", reason="ok", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=9999.0),
            ProactiveTriageRecord(dedupe_key="dotfiles:m-w2", issue_id="m-w2", repo="dotfiles", machine="", verdict="work", reason="ok", evidence="", bead_updated_at="", triaged_at=100.0, snooze_until=9999.0),
        ]
        plan = evaluate_proactive_tick(
            cfg,
            candidates=cands,
            lanes=[],
            triage_records=triages,
            now=200.0,
            fleet_role="master",
            online_workers=("archlinux", "asus-nix"),
        )
        spawned_ids = [c.issue_id for c in plan.spawn_actions]
        # archlinux: a-ef1 (pass 1) already uses 1 slot, so work_lanes=1 is now reached -> a-w1 blocked!
        self.assertIn("a-ef1", spawned_ids)
        self.assertNotIn("a-w1", spawned_ids)
        # asus-nix: x-ef1 spawns (auto_lanes=1), x-w1 blocked (work_lanes=0)
        self.assertIn("x-ef1", spawned_ids)
        self.assertNotIn("x-w1", spawned_ids)
        # Master HQ: m-w1 spawns (master_max_work_lanes=1), m-w2 blocked
        self.assertIn("m-w1", spawned_ids)
        self.assertNotIn("m-w2", spawned_ids)

        # Now with archlinux work_lanes=2, a-w1 spawns alongside a-ef1 (up to auto_lanes=2), while a-w2 stays capped.
        cfg2 = replace(cfg, worker_work_lanes={"archlinux": 2, "asus-nix": 0})
        plan2 = evaluate_proactive_tick(
            cfg2,
            candidates=cands,
            lanes=[],
            triage_records=triages,
            now=200.0,
            fleet_role="master",
            online_workers=("archlinux", "asus-nix"),
        )
        spawned_ids2 = [c.issue_id for c in plan2.spawn_actions]
        self.assertIn("a-ef1", spawned_ids2)
        self.assertIn("a-w1", spawned_ids2)
        self.assertNotIn("a-w2", spawned_ids2)

    def test_cli_config_commands_proactive_host_fleet_gate_and_kube_watch(self) -> None:
        from lib.fleet import FleetConfig, load_fleet_config, save_fleet_config
        from lib.jev_questions import load_gate_modes
        from lib.kube_watch import KubeWatchConfig, load_kube_watch_config, save_kube_watch_config
        from lib.proactive import load_proactive_config

        ctl_mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            p_path = Path(tmp) / "proactive.json"
            f_path = Path(tmp) / "fleet.json"
            k_path = Path(tmp) / "kube-watch.json"
            r_path = Path(tmp) / "releases.json"
            g_path = Path(tmp) / "gates.json"
            db_path = Path(tmp) / "state.db"
            save_fleet_config(FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",), max_lanes=2), config_path=f_path)
            save_kube_watch_config(KubeWatchConfig(enabled=True, paused=False, mode="propose_and_renovate"), config_path=k_path)

            def _run(argv: list[str]) -> dict:
                buf = io.StringIO()
                args = ctl_mod.build_parser().parse_args(argv)
                with contextlib.redirect_stdout(buf):
                    rc = args.func(args)
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            # Toggle auto_spawn_work and priority
            _run(["config", "proactive", "--enabled", "true", "--auto-spawn-work", "true", "--work-max-priority", "1", "--max-auto-lanes", "4", "--proactive-config", str(p_path), "--json"])
            pcfg = load_proactive_config(config_path=p_path, env={})
            self.assertTrue(pcfg.enabled)
            self.assertTrue(pcfg.auto_spawn_work)
            self.assertEqual(pcfg.auto_spawn_work_max_priority, 1)
            self.assertEqual(pcfg.max_auto_lanes, 4)

            # Configure Master HQ local host lanes
            _run(["config", "host", "bay-claw", "--max-lanes", "3", "--max-held-lanes", "4", "--auto-lanes", "2", "--work-lanes", "1", "--proactive-config", str(p_path), "--fleet-config", str(f_path), "--json"])
            self.assertEqual(load_fleet_config(config_path=f_path, env={}).max_lanes, 3)
            self.assertEqual(load_fleet_config(config_path=f_path, env={}).max_held_lanes, 4)
            pcfg = load_proactive_config(config_path=p_path, env={})
            self.assertEqual(pcfg.master_max_auto_lanes, 2)
            self.assertEqual(pcfg.master_max_work_lanes, 1)

            # Configure remote worker auto/work lanes + forwarded fleet.json max_lanes
            with mock.patch.object(ctl_mod, "run_remote_factory_json", return_value={"config": {"max_lanes": 5}}) as remote_spy:
                _run(["config", "host", "archlinux", "--max-lanes", "5", "--auto-lanes", "3", "--work-lanes", "2", "--proactive-config", str(p_path), "--fleet-config", str(f_path), "--json"])
                remote_spy.assert_called_once()
                self.assertEqual(remote_spy.call_args.args[0], "archlinux")
                self.assertIn("--max-lanes", remote_spy.call_args.args[1])
            pcfg = load_proactive_config(config_path=p_path, env={})
            self.assertEqual(pcfg.worker_auto_lanes, {"archlinux": 3})
            self.assertEqual(pcfg.worker_work_lanes, {"archlinux": 2})

            # Reset worker work_lanes override with -1
            _run(["config", "host", "archlinux", "--work-lanes", "-1", "--proactive-config", str(p_path), "--fleet-config", str(f_path), "--json"])
            self.assertEqual(load_proactive_config(config_path=p_path, env={}).worker_work_lanes, {})

            # Toggle gate & kube-watch
            _run(["config", "gate", "intake", "on", "--gates-config", str(g_path), "--json"])
            self.assertTrue(load_gate_modes(config_path=g_path)["intake"])
            _run(["config", "gate", "intake", "toggle", "--gates-config", str(g_path), "--json"])
            self.assertFalse(load_gate_modes(config_path=g_path)["intake"])

            _run(["config", "kube-watch", "--watch-cves", "false", "--max-beads", "7", "--kube-config", str(k_path), "--json"])
            kw = load_kube_watch_config(config_path=k_path)
            self.assertFalse(kw.watch_cves)
            self.assertEqual(kw.max_beads_per_tick, 7)

            from lib.releases import load_releases_config

            _run(["config", "releases", "--dev", "true", "--prod", "true", "--bypass-risk", "false", "--releases-config", str(r_path), "--json"])
            rcfg = load_releases_config(config_path=r_path, env={})
            self.assertTrue(rcfg.auto_deploy_dev)
            self.assertTrue(rcfg.auto_deploy_prod)
            self.assertFalse(rcfg.bypass_risk_gates)

            # config show combines all sections
            shown = _run(["--db", str(db_path), "config", "show", "--local", "--proactive-config", str(p_path), "--fleet-config", str(f_path), "--kube-config", str(k_path), "--releases-config", str(r_path), "--gates-config", str(g_path)])
            self.assertEqual([h["host"] for h in shown["hosts"]], ["bay-claw", "archlinux"])
            self.assertEqual(shown["hosts"][0]["max_lanes"], 3)
            self.assertEqual(shown["hosts"][1]["auto_lanes"], 3)
            self.assertEqual(
                shown["releases"],
                {
                    "auto_deploy_dev": True,
                    "auto_deploy_prod": True,
                    "bypass_risk_gates": False,
                    "auto_remediate_failures": False,
                    "approval_reminder_seconds": 1800.0,
                    "auto_open_deployments": True,
                },
            )

    def test_master_fleet_auto_deploys_remote_awaiting_release(self) -> None:
        from lib.controller import FactoryController
        from lib.fleet import FleetConfig, RemoteHostSnapshot
        from lib.herdr_client import HerdrClient
        from lib.ledger import FactoryLedger, ReleaseRecord
        from lib.releases import ReleaseWatcher, ReleasesConfig

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "master.db")
            herdr = HerdrClient(dry_run=True)
            watcher = ReleaseWatcher(
                ledger,
                herdr=herdr,
                releases_config=ReleasesConfig(auto_deploy_dev=True, auto_deploy_prod=True, bypass_risk_gates=False),
            )
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                fleet_config=FleetConfig(role="master", host_name="bay-claw", machines=("archlinux",)),
                release_watcher=watcher,
                dry_run=False,
            )
            prod_stage = {"name": "prod-bay", "overlay": "news-writer/overlays/prod", "images": ["news-writer-backend"]}
            rel_ok = ReleaseRecord(
                release_id="archlinux:nw-ok",
                lane_id="archlinux:nw-1",
                issue_id="nw-1",
                repo_root="/r/nw",
                repo_name="news-writer",
                repo_slug="o/nw",
                base_branch="main",
                commit_sha="a" * 40,
                pr_number=1,
                pr_url=None,
                tag="v1.2.3",
                status="await_deploy_approval",
                ci_state="success",
                ci_checks={},
                failed_checks=[],
                risk_flags=[],
                stages=[prod_stage],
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
                error_summary=None,
                last_notified_key=None,
                created_at=100.0,
                updated_at=100.0,
                completed_at=None,
                machine="archlinux",
            )
            rel_risky = ReleaseRecord(
                release_id="archlinux:sw-risky",
                lane_id="archlinux:sw-1",
                issue_id="sw-1",
                repo_root="/r/sw",
                repo_name="scenario-writer",
                repo_slug="o/sw",
                base_branch="main",
                commit_sha="b" * 40,
                pr_number=2,
                pr_url=None,
                tag="v2.0.0",
                status="await_deploy_approval",
                ci_state="success",
                ci_checks={},
                failed_checks=[],
                risk_flags=["db-migration"],
                stages=[{"name": "prod-bay", "overlay": "scenario-writer/overlays/prod", "images": ["scenario-writer-backend"]}],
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
                error_summary=None,
                last_notified_key=None,
                created_at=101.0,
                updated_at=101.0,
                completed_at=None,
                machine="archlinux",
            )
            snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                host_name="archlinux",
                ts=102.0,
                releases=[rel_ok, rel_risky],
            )
            with mock.patch("lib.controller.run_remote_factory_json", return_value={"status": "deploying"}) as spy:
                ctl._auto_deploy_remote_releases([snap], mono_now=500.0)
                spy.assert_called_once()
                self.assertEqual(spy.call_args.args[0], "archlinux")
                self.assertEqual(spy.call_args.args[1], ["release", "deploy", "nw-ok"])
                # Cooldown suppresses duplicate remote calls within 120s.
                ctl._auto_deploy_remote_releases([snap], mono_now=520.0)
                spy.assert_called_once()


class TestFleetSyncDotfiles(unittest.TestCase):
    """Tests for `factory-ctl fleet sync-dotfiles` local and multi-node behavior."""

    def _init_git_repo(self, repo: Path) -> None:
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        pkg_file = repo / "agy" / ".gemini" / "config" / "plugins" / "workflow" / "plugin.json"
        pkg_file.parent.mkdir(parents=True, exist_ok=True)
        pkg_file.write_text('{"name":"workflow"}\n', encoding="utf-8")
        repo_root = Path(__file__).resolve().parent.parent
        (repo / "agy" / ".stow-local-ignore").write_text(
            (repo_root / "agy" / ".stow-local-ignore").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (repo / "agy" / "install.py").write_text(
            (repo_root / "agy" / "install.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, text=True)

    def test_sync_local_dotfiles_dry_run_and_apply_no_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "dotfiles"
            home = base / "home"
            home.mkdir()
            self._init_git_repo(repo)

            dry = fleet.sync_local_dotfiles(
                repo_dir=repo,
                target_home=home,
                packages=["agy"],
                pull=False,
                dry_run=True,
            )
            self.assertTrue(dry["ok"], dry)
            self.assertEqual(dry["would_apply"], ["agy"])
            self.assertFalse((home / ".gemini/config/plugins/workflow/plugin.json").exists())
            self.assertFalse((home / ".gemini/antigravity-cli/keybindings.json").exists())

            applied = fleet.sync_local_dotfiles(
                repo_dir=repo,
                target_home=home,
                packages=["agy"],
                pull=False,
                dry_run=False,
            )
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["applied"], ["agy"])
            target_link = home / ".gemini/config/plugins/workflow/plugin.json"
            self.assertTrue(target_link.is_symlink())
            self.assertEqual(target_link.resolve(), (repo / "agy/.gemini/config/plugins/workflow/plugin.json").resolve())
            agy_settings = home / ".gemini/antigravity-cli/settings.json"
            self.assertTrue(agy_settings.is_file())
            self.assertEqual(
                json.loads(agy_settings.read_text(encoding="utf-8")),
                {"editorMode": "vim", "vimInsertFirst": True, "altScreenMode": "always"},
            )
            agy_keybindings = home / ".gemini/antigravity-cli/keybindings.json"
            self.assertTrue(agy_keybindings.is_file())
            self.assertEqual(
                json.loads(agy_keybindings.read_text(encoding="utf-8")),
                {
                    "vim.insert.insert_newline": ["alt+enter", "ctrl+j", "shift+enter"],
                    "vim.insert.submit": ["ctrl+enter", "ctrl+s", "enter"],
                },
            )

    def test_sync_local_dotfiles_rejects_dirty_worktree_on_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "dotfiles"
            home = base / "home"
            home.mkdir()
            self._init_git_repo(repo)
            (repo / "agy/.gemini/config/plugins/workflow/plugin.json").write_text('{"name":"dirty"}\n', encoding="utf-8")

            res = fleet.sync_local_dotfiles(
                repo_dir=repo,
                target_home=home,
                packages=["agy"],
                pull=True,
                dry_run=False,
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res["dirty"])
            self.assertEqual(res["pull_skipped"], "dirty_worktree")

    def test_sync_local_dotfiles_reports_stow_conflict_without_clobbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "dotfiles"
            home = base / "home"
            home.mkdir()
            self._init_git_repo(repo)
            conflict = home / ".gemini/config/plugins/workflow/plugin.json"
            conflict.parent.mkdir(parents=True, exist_ok=True)
            conflict.write_text("local-real-file\n", encoding="utf-8")

            res = fleet.sync_local_dotfiles(
                repo_dir=repo,
                target_home=home,
                packages=["agy"],
                pull=False,
                dry_run=False,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["failed"], 1)
            self.assertEqual(res["conflicts"][0]["package"], "agy")
            self.assertEqual(conflict.read_text(encoding="utf-8"), "local-real-file\n")

    def test_sync_fleet_dotfiles_handles_connected_and_offline_machines(self) -> None:
        cfg = FleetConfig(role="master", host_name="bay-claw")
        machines = [
            FleetMachine(name="archlinux", state="connected"),
            FleetMachine(name="asus-nix", state="offline", why="unreachable"),
        ]

        def fake_local(**_kwargs):
            return {"ok": True, "head_sha": "abc1234", "pulled": True, "applied": ["agy", "factory"], "failed": 0}

        def fake_remote(machine, **_kwargs):
            return {"ok": True, "head_sha": "abc1234", "pulled": True, "applied": ["agy"], "failed": 0}

        report = fleet.sync_fleet_dotfiles(
            cfg,
            machines_override=machines,
            local_sync_fn=fake_local,
            remote_sync_fn=fake_remote,
        )
        self.assertTrue(report["summary"]["ok"])
        self.assertEqual(report["offline_machines"], ["asus-nix"])
        self.assertEqual(report["summary"]["applied_packages"], 3)
        text = fleet.format_fleet_sync_dotfiles_text(report)
        self.assertIn("bay-claw", text)
        self.assertIn("archlinux", text)
        self.assertIn("asus-nix: offline", text)

    def test_sync_local_dotfiles_runs_codex_installer_check_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "dotfiles"
            home = base / "home"
            home.mkdir()
            self._init_git_repo(repo)
            inst = repo / "codex" / "install.py"
            inst.parent.mkdir(parents=True, exist_ok=True)
            inst.write_text("import sys\nprint('ok', sys.argv[1:])\n", encoding="utf-8")

            res = fleet.sync_local_dotfiles(
                repo_dir=repo,
                target_home=home,
                packages=["codex"],
                pull=False,
                dry_run=False,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["applied"], ["codex"])

    def test_factory_ctl_parses_sync_dotfiles_subcommand(self) -> None:
        mod = _load_factory_ctl_module()
        parser = mod.build_parser()
        args = parser.parse_args(["fleet", "sync-dotfiles", "--dry-run", "--local", "--no-pull", "--package", "agy", "--json"])
        self.assertEqual(args.fleet_cmd, "sync-dotfiles")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.local)
        self.assertTrue(args.no_pull)
        self.assertEqual(args.package, ["agy"])
        self.assertTrue(args.json)

        up_args = parser.parse_args(["up", "--worker", "--if-worker", "--ensure-pane", "--no-focus"])
        self.assertTrue(up_args.worker)
        self.assertTrue(up_args.if_worker)
        self.assertTrue(up_args.ensure_pane)
        self.assertTrue(up_args.no_focus)

    def test_ensure_factory_systemd_units_role_and_linger_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "factory"
            unit_dir = home / ".config" / "systemd" / "user"
            cfg_dir.mkdir(parents=True)
            unit_dir.mkdir(parents=True)
            (unit_dir / "factory-watch.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-worker-space.service").write_text("[Unit]\n", encoding="utf-8")

            # Master ensures only factory-watch.service, never factory-worker-space.service.
            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "master"}), encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(argv, **_kwargs):
                calls.append(list(argv))
                if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-enabled"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="enabled\n", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="active\n", stderr="")
                if argv[0] == "loginctl":
                    return subprocess.CompletedProcess(argv, 0, stdout="yes\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                master_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(master_res["services"], {"factory-watch.service": "already_active"})
            self.assertTrue(master_res["linger"])
            self.assertEqual(master_res["warnings"], [])

            # Worker enables+starts both units when linked/inactive and warns when linger is off.
            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "worker"}), encoding="utf-8")
            calls.clear()

            def fake_worker_run(argv, **_kwargs):
                calls.append(list(argv))
                if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-enabled"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="linked\n", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
                if argv[:4] == ["systemctl", "--user", "enable", "--now"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[0] == "loginctl":
                    return subprocess.CompletedProcess(argv, 0, stdout="no\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_worker_run
            ):
                worker_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                worker_res["services"],
                {
                    "factory-watch.service": "enabled_started",
                    "factory-worker-space.service": "enabled_started",
                },
            )
            self.assertFalse(worker_res["linger"])
            self.assertTrue(any("enable-linger" in w for w in worker_res["warnings"]))
            self.assertIn(["systemctl", "--user", "enable", "--now", "factory-watch.service"], calls)
            self.assertIn(["systemctl", "--user", "enable", "--now", "factory-worker-space.service"], calls)

            # Unavailable user systemd bus degrades cleanly without failing sync.
            def fake_unavail(argv, **_kwargs):
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Failed to connect to bus")

            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_unavail
            ):
                unavail_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                unavail_res["services"],
                {
                    "factory-watch.service": "skipped_systemd_unavailable",
                    "factory-worker-space.service": "skipped_systemd_unavailable",
                },
            )
            self.assertEqual(len(unavail_res["warnings"]), 1)

            # Format output includes services and warnings.
            text = fleet.format_fleet_sync_dotfiles_text(
                {
                    "dry_run": False,
                    "host": "bay-claw",
                    "role": "master",
                    "hosts": {
                        "asus-nix": {
                            "ok": True,
                            "head_sha": "abc1234",
                            "pulled": True,
                            "applied": ["factory"],
                            "services": worker_res["services"],
                            "warnings": worker_res["warnings"],
                            "failed": 0,
                        }
                    },
                    "offline_machines": [],
                    "summary": {"ok": True, "applied_packages": 1, "would_apply_packages": 0, "failed_hosts": 0},
                }
            )
            self.assertIn("factory-worker-space.service=enabled_started", text)
            self.assertIn("enable-linger", text)

    def test_sync_local_dotfiles_dry_run_skips_systemd_ensure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "dotfiles"
            home = base / "home"
            home.mkdir()
            self._init_git_repo(repo)
            with mock.patch("lib.fleet._ensure_factory_systemd_units") as mock_ensure:
                res = fleet.sync_local_dotfiles(
                    repo_dir=repo,
                    target_home=home,
                    packages=["agy"],
                    pull=False,
                    dry_run=True,
                )
            self.assertTrue(res["ok"])
            mock_ensure.assert_not_called()

    def test_relay_ceo_packet_to_master_skips_busy_and_rejects_not_started(self) -> None:
        pkt = {"event": "BLOCKED", "lane_id": "lane-1", "stage": "plan"}
        for busy_status in ("working", "blocked"):
            calls: list[list[str]] = []

            def fake_run_busy(argv: list[str], _timeout: float | None = None, st: str = busy_status) -> dict[str, Any]:
                calls.append(argv)
                return {
                    "terminals": [
                        {
                            "address": "bay-claw/t37",
                            "state": "live",
                            "status": st,
                            "labels": {"factory.agent": "ceo"},
                        }
                    ]
                }

            ok, detail = relay_ceo_packet_to_master("bay-claw", pkt, host_name="worker-a", run_fn=fake_run_busy)
            self.assertFalse(ok)
            self.assertIn(f"master ceo busy ({busy_status})", detail)
            self.assertFalse(any("send" in c for c in calls))

        def fake_run_not_started(argv: list[str], _timeout: float | None = None) -> dict[str, Any]:
            if argv[1] == "ls":
                return {
                    "terminals": [
                        {
                            "address": "bay-claw/t37",
                            "state": "live",
                            "status": "done",
                            "labels": {"factory.agent": "ceo"},
                        }
                    ]
                }
            return {"started": False}

        ok_ns, detail_ns = relay_ceo_packet_to_master("bay-claw", pkt, host_name="worker-a", run_fn=fake_run_not_started)
        self.assertFalse(ok_ns)
        self.assertIn("not started", detail_ns)

    def test_worker_wake_ceo_busy_master_defers_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "demo"
            wt_dir = td / "worktrees"
            self._init_git_repo(repo)
            ledger = FactoryLedger(db_path=td / "state.db")
            herdr = HerdrClient(dry_run=False)
            worker_cfg = FleetConfig(role="worker", host_name="worker-a", master="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=worker_cfg,
                dry_run=False,
            )
            with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
                lane = ctl.spawn(repo, "wk-1", title="Worker lane", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane = ledger.update_lane(lane.lane_id, status="NEEDS_CEO")
            pkt = {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan", "failure": "blocked"}

            with (
                mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(False, "master ceo busy (working) at bay-claw/t37")),
                mock.patch.object(herdr, "notification_show") as notif_mock,
            ):
                woke = ctl._wake_ceo(lane, "block:plan:wk1", pkt)
            self.assertTrue(woke)
            notif_mock.assert_not_called()
            self.assertEqual(ledger.list_alerts(open_only=True, lane_id=lane.lane_id), [])
            updated = ledger.get_lane(lane.lane_id)
            assert updated is not None
            self.assertEqual(updated.ceo_wake_pending, 1)

            pending_pkts = ctl._collect_pending_ceo_packets()
            self.assertEqual(len(pending_pkts), 1)
            self.assertNotIn("relayed_to_master", pending_pkts[0])

            # Worker pending retry clears ceo_wake_pending=0 once Master CEO is idle.
            ledger.update_lane(lane.lane_id, last_ceo_wake_at=time.time() - 60.0)
            with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(True, "bay-claw/t37")) as relay_mock:
                ctl._rehydrate_pending_ceo_wakes()
            relay_mock.assert_called_once()
            self.assertEqual(ledger.get_lane(lane.lane_id).ceo_wake_pending, 0)

    def test_worker_stale_needs_ceo_retry_propagates_retry_key_and_respects_busy_master(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "demo-ws"
            wt_dir = td / "worktrees"
            self._init_git_repo(repo)
            ledger = FactoryLedger(db_path=td / "state.db")
            herdr = HerdrClient(dry_run=False)
            worker_cfg = FleetConfig(role="worker", host_name="worker-a", master="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=worker_cfg,
                dry_run=False,
            )
            with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
                lane = ctl.spawn(repo, "ws-1", title="Worker stale", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane = ledger.update_lane(
                lane.lane_id,
                status="NEEDS_CEO",
                last_ceo_wake_key="block:plan:ws1",
                last_ceo_wake_at=time.time() - 30.0,
                ceo_wakes=1,
                ceo_wake_retries=0,
                ceo_wake_pending=0,
            )
            ledger.record_event(
                "ceo_wake",
                {"wake_key": "block:plan:ws1", "relayed_to_master": "bay-claw", "packet": {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan"}},
                lane_id=lane.lane_id,
            )

            with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "2", "FACTORY_CEO_WAKE_PENDING_RETRY_SECONDS": "0"}):
                with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(False, "master ceo busy (working) at bay-claw/t37")):
                    res_busy = ctl._maybe_retry_stale_needs_ceo(lane)
                self.assertEqual(res_busy.ceo_wake_retries, 0)

                with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(True, "bay-claw/t37")):
                    res_ok = ctl._maybe_retry_stale_needs_ceo(res_busy)
                self.assertEqual(res_ok.ceo_wake_retries, 1)
                self.assertEqual(res_ok.ceo_wakes, 2)

            pkts = ctl._collect_pending_ceo_packets()
            self.assertEqual(len(pkts), 1)
            self.assertEqual(pkts[0].get("wake_retry"), 1)
            wkey = FactoryController._fleet_wake_key("worker-a", pkts[0])
            self.assertTrue(wkey.endswith(":retry:1"), wkey)

    def test_worker_offline_master_non_busy_failure_still_escalates_at_max_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "demo-wo"
            wt_dir = td / "worktrees"
            self._init_git_repo(repo)
            ledger = FactoryLedger(db_path=td / "state.db")
            herdr = HerdrClient(dry_run=False)
            worker_cfg = FleetConfig(role="worker", host_name="worker-a", master="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=worker_cfg,
                dry_run=False,
            )
            with mock.patch.object(herdr, "is_inside_herdr", return_value=False):
                lane = ctl.spawn(repo, "wo-1", title="Worker offline", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            lane = ledger.update_lane(
                lane.lane_id,
                status="NEEDS_CEO",
                last_ceo_wake_key="block:plan:wo1",
                last_ceo_wake_at=time.time() - 30.0,
                ceo_wakes=1,
                ceo_wake_retries=0,
                ceo_wake_pending=0,
            )
            ledger.record_event(
                "ceo_wake",
                {"wake_key": "block:plan:wo1", "packet": {"event": "BLOCKED", "lane_id": lane.lane_id, "stage": "plan"}},
                lane_id=lane.lane_id,
            )

            with mock.patch.dict(os.environ, {"FACTORY_NEEDS_CEO_RETRY_SECONDS": "10", "FACTORY_NEEDS_CEO_MAX_RETRIES": "1", "FACTORY_CEO_WAKE_PENDING_RETRY_SECONDS": "0"}):
                with mock.patch("lib.controller.relay_ceo_packet_to_master", return_value=(False, "master ceo discovery failed: unreachable")):
                    after_retry = ctl._maybe_retry_stale_needs_ceo(lane)
                self.assertEqual(after_retry.ceo_wake_retries, 1)
                self.assertEqual(after_retry.ceo_wake_pending, 0)

                after_retry = ledger.update_lane(lane.lane_id, last_ceo_wake_at=time.time() - 30.0)
                with mock.patch.object(herdr, "notification_show") as notif_mock:
                    escalated = ctl._maybe_retry_stale_needs_ceo(after_retry)
                notif_mock.assert_called_once()
                self.assertEqual(escalated.status, "NEEDS_USER")
                self.assertEqual(escalated.human_escalations, 1)
                alerts = ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0].source, "blocker")

    def test_is_missing_issue_error_classification(self) -> None:
        self.assertTrue(is_missing_issue_error("Issue thinker-9g3 not found"))
        self.assertTrue(is_missing_issue_error("Error: bead kube-2d7uj does not exist"))
        self.assertTrue(is_missing_issue_error("no issue found"))
        self.assertTrue(is_missing_issue_error("unknown issue foo-1"))
        self.assertTrue(is_missing_issue_error("thinker-9g3 not found", "thinker-9g3"))

        self.assertFalse(is_missing_issue_error(""))
        self.assertFalse(is_missing_issue_error("No beads database found"))
        self.assertFalse(is_missing_issue_error("beads database not found: issue x not found"))
        self.assertFalse(is_missing_issue_error("repo_not_found"))
        self.assertFalse(is_missing_issue_error("file not found"))
        self.assertFalse(is_missing_issue_error("command not found"))
        self.assertFalse(is_missing_issue_error("Error 1105: database locked"))
        self.assertFalse(is_missing_issue_error("ssh timeout"))
        self.assertFalse(is_missing_issue_error("foo not found", "thinker-9g3"))

    def test_spawn_worker_missing_issue_retries_master_sync_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "demo-sync-ok"
            wt_dir = td / "worktrees"
            self._init_git_repo(repo)
            (repo / ".beads").mkdir()
            ledger = FactoryLedger(db_path=td / "state.db")
            herdr = HerdrClient(dry_run=True)
            worker_cfg = FleetConfig(role="worker", host_name="worker-a", master="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=worker_cfg,
                dry_run=False,
            )
            synced = {"done": False}

            def fake_bd(_root: Path, argv: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
                if not synced["done"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Issue w-1 not found")
                payload = json.dumps([{"id": "w-1", "title": "Synced From Master", "description": "Fresh body"}])
                return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

            def fake_remote_sync(machine: str, argv: list[str], **_kw: object) -> dict[str, object]:
                self.assertEqual(machine, "bay-claw")
                self.assertEqual(
                    argv,
                    ["fleet", "sync-beads", "--repo", repo.name, "--machine", "worker-a", "--json"],
                )
                synced["done"] = True
                return {"summary": {"ok": True, "synced_repos": 1}, "offline_machines": []}

            with (
                mock.patch("lib.controller._run_bd_readonly", side_effect=fake_bd),
                mock.patch("lib.controller.run_remote_factory_json", side_effect=fake_remote_sync) as remote_mock,
                mock.patch("lib.controller.sync_fleet_beads") as local_sync_mock,
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
            ):
                lane = ctl.spawn(repo, "w-1", worktree_base_dir=wt_dir, use_herdr_worktree=False)

            remote_mock.assert_called_once()
            local_sync_mock.assert_not_called()
            task = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["title"], "Synced From Master")
            self.assertEqual(task["body"], "Fresh body")
            events = [ev for ev in ledger.list_events() if ev.kind == "spawn_beads_sync_retry"]
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].payload["recovered"])
            self.assertEqual(events[0].payload["sync"]["mode"], "worker_master_sync")

    def test_spawn_worker_missing_issue_falls_back_local_and_raises_if_still_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            repo = td / "demo-sync-fail"
            wt_dir = td / "worktrees"
            self._init_git_repo(repo)
            (repo / ".beads").mkdir()
            ledger = FactoryLedger(db_path=td / "state.db")
            herdr = HerdrClient(dry_run=True)
            worker_cfg = FleetConfig(role="worker", host_name="worker-a", master="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=worker_cfg,
                dry_run=False,
            )

            def fake_bd(_root: Path, argv: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Issue w-2 not found")

            with (
                mock.patch("lib.controller._run_bd_readonly", side_effect=fake_bd),
                mock.patch("lib.controller.run_remote_factory_json", side_effect=RuntimeError("master unreachable")) as remote_mock,
                mock.patch(
                    "lib.controller.sync_fleet_beads",
                    return_value={"summary": {"ok": True, "synced_repos": 0}},
                ) as local_sync_mock,
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
            ):
                with self.assertRaisesRegex(RuntimeError, r"Issue w-2 not found in .* after targeted beads sync"):
                    ctl.spawn(repo, "w-2", worktree_base_dir=wt_dir, use_herdr_worktree=False)

            remote_mock.assert_called_once()
            local_sync_mock.assert_called_once()
            self.assertTrue(local_sync_mock.call_args.kwargs["local_only"])
            self.assertEqual(local_sync_mock.call_args.kwargs["repo_filter"], [repo.name])
            events = [ev for ev in ledger.list_events() if ev.kind == "spawn_beads_sync_retry"]
            self.assertEqual(len(events), 1)
            self.assertFalse(events[0].payload["recovered"])
            self.assertEqual(events[0].payload["sync"]["mode"], "worker_local_fallback")

    def test_spawn_master_and_standalone_missing_issue_retry_and_no_beads_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            beads_repo = td / "demo-beads"
            plain_repo = td / "demo-plain"
            wt_dir = td / "worktrees"
            self._init_git_repo(beads_repo)
            self._init_git_repo(plain_repo)
            (beads_repo / ".beads").mkdir()

            herdr = HerdrClient(dry_run=True)

            master_ledger = FactoryLedger(db_path=td / "master.db")
            master_ctl = FactoryController(
                ledger=master_ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
                dry_run=False,
            )
            recovered = {"done": False}

            def fake_bd_master(_root: Path, argv: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
                if not recovered["done"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Issue m-1 not found")
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps([{"id": "m-1", "title": "Master Synced", "description": ""}]),
                    stderr="",
                )

            def fake_master_sync(_cfg: FleetConfig, **kwargs: object) -> dict[str, object]:
                self.assertEqual(kwargs.get("repo_filter"), [beads_repo.name])
                self.assertNotIn("local_only", kwargs)
                recovered["done"] = True
                return {"summary": {"ok": True, "synced_repos": 1}, "offline_machines": ["asus-nix"]}

            with (
                mock.patch("lib.controller._run_bd_readonly", side_effect=fake_bd_master),
                mock.patch("lib.controller.sync_fleet_beads", side_effect=fake_master_sync) as sync_mock,
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
            ):
                lane_m = master_ctl.spawn(beads_repo, "m-1", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            sync_mock.assert_called_once()
            task_m = json.loads((Path(lane_m.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task_m["title"], "Master Synced")

            sa_ledger = FactoryLedger(db_path=td / "standalone.db")
            sa_ctl = FactoryController(
                ledger=sa_ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=FleetConfig(role="standalone", host_name="local-box"),
                dry_run=False,
            )
            with (
                mock.patch(
                    "lib.controller._run_bd_readonly",
                    return_value=subprocess.CompletedProcess(["show"], 1, stdout="", stderr="Issue s-1 not found"),
                ),
                mock.patch("lib.controller.run_remote_factory_json") as remote_mock,
                mock.patch(
                    "lib.controller.sync_fleet_beads",
                    return_value={"summary": {"ok": True, "skipped_no_remote": 1}},
                ) as sync_sa_mock,
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
            ):
                lane_s = sa_ctl.spawn(beads_repo, "s-1", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            remote_mock.assert_not_called()
            sync_sa_mock.assert_called_once()
            self.assertTrue(sync_sa_mock.call_args.kwargs["local_only"])
            task_s = json.loads((Path(lane_s.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task_s["title"], "s-1")

            with (
                mock.patch("lib.controller._probe_beads_issue") as probe_mock,
                mock.patch("lib.controller._read_beads_issue", return_value={}),
                mock.patch("lib.controller.sync_fleet_beads") as sync_plain_mock,
                mock.patch.object(herdr, "is_inside_herdr", return_value=False),
            ):
                lane_p = sa_ctl.spawn(plain_repo, "p-1", worktree_base_dir=wt_dir, use_herdr_worktree=False)
            probe_mock.assert_not_called()
            sync_plain_mock.assert_not_called()
            task_p = json.loads((Path(lane_p.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task_p["title"], "p-1")

    def test_sync_fleet_beads_converge_pull_survives_single_repo_failure(self) -> None:
        cfg = FleetConfig(role="master", host_name="bay-claw")
        machines = [FleetMachine(name="archlinux", state="connected")]
        local_calls: list[dict[str, object]] = []

        def fake_local(_repos, **kw):
            local_calls.append(dict(kw))
            if kw.get("push") is False:
                return {"ok": True, "synced": 1, "failed": 0, "repos": [{"repo": "ansible", "ok": True}]}
            return {
                "ok": False,
                "synced": 1,
                "pushed": 0,
                "pushed_repos": [],
                "failed": 1,
                "repos": [
                    {"repo": "ansible", "ok": True},
                    {"repo": "vidarh", "ok": False, "error": "merge conflict"},
                ],
            }

        def fake_remote(_m, **kw):
            return {
                "ok": False,
                "synced": 1,
                "pushed": 2,
                "pushed_repos": ["ansible", "vidarh"],
                "failed": 1,
                "repos": [
                    {"repo": "ansible", "ok": True},
                    {"repo": "uploader", "ok": False, "error": "no branches"},
                ],
            }

        rep = sync_fleet_beads(
            cfg,
            local_repos=[],
            machines_override=machines,
            local_beads_fn=lambda _r: {"repo_paths": [], "issues": [], "closed_issues": {}},
            remote_snapshot_fn=lambda m: RemoteHostSnapshot(
                machine=m,
                state="connected",
                ok=True,
                beads_snapshot={"repo_paths": [], "issues": [], "closed_issues": {}},
            ),
            local_sync_fn=fake_local,
            remote_sync_fn=fake_remote,
        )
        self.assertEqual(len(local_calls), 2)
        self.assertEqual(list(local_calls[1]["repo_filter"]), ["ansible"])
        self.assertTrue(rep["hosts"]["bay-claw"]["converge_pull"]["ok"])
        self.assertEqual(rep["summary"]["failed_repos"], 2)

    def test_master_auto_syncs_worker_dotfiles_on_reconnect_and_sha_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ledger = FactoryLedger(db_path=td / "master.db")
            herdr = HerdrClient(dry_run=True)
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                prompts_dir=FACTORY_CFG_DIR / "prompts",
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
                dry_run=True,
            )
            synced_machines: list[str] = []

            def fake_remote_sync(machine: str, **_kw: object) -> dict[str, object]:
                synced_machines.append(machine)
                return {"ok": True, "pulled": True, "head_sha": "aaaa111"}

            with (
                mock.patch("lib.fleet._run_remote_sync_dotfiles", side_effect=fake_remote_sync),
                mock.patch("lib.fleet._local_dotfiles_head_sha", return_value="aaaa1111"),
                mock.patch.dict(os.environ, {"FACTORY_GIT_AUTO_PULL": "1"}, clear=False),
            ):
                ctl._apply_fleet_snapshots(
                    [
                        RemoteHostSnapshot(machine="asus-nix", state="unreachable", ok=False, role="worker"),
                        RemoteHostSnapshot(
                            machine="archlinux",
                            state="connected",
                            ok=True,
                            role="worker",
                            dotfiles_sha="bbbb2222",
                        ),
                    ],
                    mono_now=100.0,
                )
                for th in list(ctl._fleet_dotfiles_sync_threads.values()):
                    th.join(timeout=2.0)
                self.assertEqual(synced_machines, ["archlinux"])

                ctl._apply_fleet_snapshots(
                    [
                        RemoteHostSnapshot(
                            machine="asus-nix",
                            state="connected",
                            ok=True,
                            role="worker",
                            dotfiles_sha="aaaa1111",
                        ),
                        RemoteHostSnapshot(
                            machine="archlinux",
                            state="connected",
                            ok=True,
                            role="worker",
                            dotfiles_sha="bbbb2222",
                        ),
                    ],
                    mono_now=150.0,
                )
                for th in list(ctl._fleet_dotfiles_sync_threads.values()):
                    th.join(timeout=2.0)
                self.assertEqual(synced_machines, ["archlinux", "asus-nix"])

            events = ledger.list_events(kind="fleet_worker_dotfiles_synced", limit=20)
            reasons = {e.payload["machine"]: e.payload["reason"] for e in events}
            self.assertEqual(reasons, {"archlinux": "dotfiles_sha_drift", "asus-nix": "reconnected"})


if __name__ == "__main__":
    unittest.main()
