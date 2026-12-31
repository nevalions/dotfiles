from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib import agy_watch as aw_mod
from lib import capabilities as cap_mod
from lib import fleet as fleet_mod
from lib.beads import BeadIssue
from lib.herdr_backends import AGY_EXPERIMENTS_REFRESHED_MARKER, AGY_MODEL_PROPAGATED_MARKER
from lib.ledger import FactoryLedger

SAMPLE_AGY_HELP = """Usage of agy:
  --add-dir                       Add a directory to the workspace
  --agent                         Agent for the current CLI session
  -c                              Short alias for --continue
  --continue                      Continue the most recent conversation
  --conversation                  Resume a previous conversation by ID
  --dangerously-skip-permissions  Auto-approve all tool permission requests
  --disable-slash-commands        Disable slash command and skill expansion in print mode
  --effort                        Reasoning effort
  --hub                           Serve Web UI
  --hub-port                      Port for Web UI
  -i                              Short alias for --prompt-interactive
  --input-format                  Input format
  --json-schema                   JSON schema
  --log-file                      Override CLI log file path
  --mode                          Set agent execution mode
  --model                         Model for current CLI session
  --new-project                   Create a new project
  --no-server                     Run with embedded LS
  --output-format                 Output format
  -p                              Short alias for --print
  --print                         Run single prompt non-interactively
  --print-timeout                 Print timeout
  --project                       Project ID or name
  --prompt                        Alias for --print
  --prompt-interactive            Run initial prompt interactively
  -r                              Short alias for --conversation
  --remote-agent                  Remote agent
  --remote-control                Remote control
  --resume                        Alias for --conversation
  --sandbox                       Run in a sandbox
  --server                        Attach to shared server
  --settings                      Settings JSON or path

Available subcommands:
  acp             Start ACP
  agent           List available agents
  agents          List available agents
  agentview       Open Agent View
  changelog       Show changelog
  conversations   Manage conversations
  help            Show help
  install         Configure paths
  login           Sign in
  logout          Sign out
  mcp             Manage MCP servers
  mic-serve       Serve mic
  models          List available models
  plugin          Manage plugins
  plugins         Alias for plugin
  remote-control  Remote control
  server          Manage shared server
  update          Update CLI
  usage           Show account quota usage
"""

SAMPLE_MODELS_STDOUT = (
    "\r⠋ Fetching available models...\r⠙ Fetching available models...\r"
    "gemini-4-neon-high            Gemini 4 Neon (High)\n"
    "gemini-4-hydrogen-high        Gemini 4 Hydrogen (High)\n"
    "gemini-4-hydrogen-medium      Gemini 4 Hydrogen (Medium)\n"
    "gemini-4-hydrogen-low         Gemini 4 Hydrogen (Low)\n"
    "gemini-helium-high            Gemini Helium (High)\n"
    "gemini-helium-xhigh           Gemini Helium (XHigh)\n"
    "gemini-pro-orchestrator-neon  Orchestrator (Neon)\n"
)


def _make_fake_agy_runner(
    *,
    version: str = "1.6.0",
    help_text: str = SAMPLE_AGY_HELP,
    models_stdout: str = SAMPLE_MODELS_STDOUT,
    print_stderr: str = "",
    print_rc: int = 0,
    fire_hook: bool = True,
    log_text: str | None = None,
):
    effective_log = (
        f"I1218 19:00:00.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label=\"Gemini Helium (High)\"\n"
        f"I1218 19:00:01.000 1 experiment_manager.go:94] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n"
        if log_text is None
        else log_text
    )

    def runner(cmd, **kwargs):
        args = list(cmd)
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, stdout=f"{version}\n", stderr="")
        if "--help" in args:
            return subprocess.CompletedProcess(args, 0, stdout=help_text, stderr="")
        if len(args) >= 2 and args[1] == "models":
            return subprocess.CompletedProcess(args, 0, stdout=models_stdout, stderr="")
        if "--print" in args:
            if "--log-file" in args:
                log_path = Path(args[args.index("--log-file") + 1])
                log_path.write_text(effective_log, encoding="utf-8")
            cwd = Path(kwargs.get("cwd") or ".")
            hooks_file = cwd / ".agents" / "hooks.json"
            if fire_hook and hooks_file.is_file():
                hooks_doc = json.loads(hooks_file.read_text(encoding="utf-8"))
                hook_cmd = hooks_doc["agy-smoke-hook"]["PreInvocation"][0]["command"]
                subprocess.run(
                    hook_cmd,
                    shell=True,
                    input=json.dumps({"invocationNum": 0, "conversationId": "smoke-conv-1"}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
            stream = "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "smoke-conv-1", "init": {"model": "gemini-4-hydrogen-low"}}),
                    json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "OK"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\n"}}),
                ]
            )
            return subprocess.CompletedProcess(args, print_rc, stdout=stream + "\n", stderr=print_stderr)
        raise AssertionError(f"Unexpected agy invocation: {args}")

    return runner


class AgyWatchAndSmokeTests(unittest.TestCase):
    def test_semver_and_help_and_models_parsers(self) -> None:
        self.assertEqual(aw_mod.parse_semver("1.6.0"), (1, 6, 0, 1, ""))
        self.assertTrue(aw_mod.is_newer_version("1.6.1", "1.6.0"))
        self.assertTrue(aw_mod.is_newer_version("1.6.0", "1.6.0-rc.1"))
        self.assertFalse(aw_mod.is_newer_version("1.6.0-rc.1", "1.6.0"))
        self.assertFalse(aw_mod.is_newer_version("1.5.30", "1.6.0"))
        self.assertFalse(aw_mod.is_newer_version("1.6.0", "1.6.0"))
        with self.assertRaises(ValueError):
            aw_mod.validate_releases_url("file:///etc/passwd")
        self.assertEqual(aw_mod.validate_releases_url("https://antigravity.google/api/releases.json"), "https://antigravity.google/api/releases.json")

        flags, subcmds = aw_mod.parse_agy_help(SAMPLE_AGY_HELP)
        self.assertTrue(aw_mod.REQUIRED_FACTORY_FLAGS.issubset(flags))
        self.assertIn("server", subcmds)
        self.assertIn("agentview", subcmds)

        models = aw_mod.parse_agy_models_output(SAMPLE_MODELS_STDOUT)
        self.assertIn("gemini-4-neon-high", models)
        self.assertIn("gemini-4-hydrogen-low", models)
        self.assertIn("gemini-helium-high", models)

    def test_capabilities_and_fleet_snapshot_carry_agy_version(self) -> None:
        ver = cap_mod.probe_agy_version(
            which_fn=lambda name: "/usr/local/bin/agy" if name == "agy" else None,
            run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="1.6.0\n", stderr=""),
        )
        self.assertEqual(ver, "1.6.0")

        caps = cap_mod.probe_host_capabilities(
            host_name="box-1",
            which_fn=lambda name: f"/usr/bin/{name}",
            hc_probe_fn=lambda _b: True,
            ram_gb_fn=lambda: 16.0,
            disk_gb_fn=lambda _p: 100.0,
            kube_contexts_fn=lambda: (),
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
            honcho_plugin_fn=lambda: True,
            honcho_key_fn=lambda: True,
            semgrep_socks_probe_fn=lambda: True,
            sops_age_key_fn=lambda: True,
            agy_version_fn=lambda: "1.6.0",
        )
        self.assertEqual(caps.agy_version, "1.6.0")
        self.assertIn("agy=1.6.0", cap_mod.format_capabilities_text(caps, []))

        snap = fleet_mod.deserialize_remote_snapshot("bay-claw", {"host": "bay-claw", "role": "worker", "agy_version": "1.6.0"})
        self.assertEqual(snap.agy_version, "1.6.0")
        legacy_snap = fleet_mod.deserialize_remote_snapshot("old-worker", {"host": "old-worker", "role": "worker"})
        self.assertEqual(legacy_snap.agy_version, "")

    def test_run_agy_smoke_ok_warn_fail_and_skip_network(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-iso-cfg-") as iso_td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(iso_td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(iso_td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(iso_td) / "experiments.json"),
            },
        ):
            self._run_agy_smoke_ok_warn_fail_and_skip_network_impl()

    def _run_agy_smoke_ok_warn_fail_and_skip_network_impl(self) -> None:
        ok_res = aw_mod.run_agy_smoke(
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(),
        )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["status"], "ok")
        self.assertEqual(ok_res["version"], "1.6.0")
        self.assertTrue(ok_res["checks"]["print_stream_and_hook"]["hook_fired"])
        self.assertTrue(ok_res["checks"]["cli_log_markers"]["experiments_refreshed"])
        self.assertTrue(ok_res["checks"]["cli_log_markers"]["model_propagated"])

        warn_help = SAMPLE_AGY_HELP.replace("  --sandbox", "  --brand-new-flag  New flag\n  --sandbox") + "  newcmd          New subcmd\n"
        warn_res = aw_mod.run_agy_smoke(
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(help_text=warn_help),
        )
        self.assertEqual(warn_res["status"], "warn")
        self.assertEqual(warn_res["checks"]["cli_flags"]["new_flags"], ["--brand-new-flag"])
        self.assertEqual(warn_res["checks"]["cli_flags"]["new_subcommands"], ["newcmd"])

        fail_hook = aw_mod.run_agy_smoke(
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(fire_hook=False),
        )
        self.assertEqual(fail_hook["status"], "fail")
        self.assertIn("print_stream_and_hook", fail_hook["failed_checks"])

        fail_log = aw_mod.run_agy_smoke(
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(
                log_text='E1218 19:00:00.000 1 common.go:360] failed to apply model override: --effort is not supported\n'
            ),
        )
        self.assertEqual(fail_log["status"], "fail")
        self.assertIn("cli_log_markers", fail_log["failed_checks"])

        fail_model = aw_mod.run_agy_smoke(
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(models_stdout="gemini-4-hydrogen-low  Low\n"),
        )
        self.assertEqual(fail_model["status"], "fail")
        self.assertIn("models", fail_model["failed_checks"])

        offline = aw_mod.run_agy_smoke(
            skip_network=True,
            host_name="archlinux",
            dotfiles_repo=REPO_ROOT,
            which_fn=lambda _b: "/usr/local/bin/agy",
            run_fn=_make_fake_agy_runner(),
        )
        self.assertEqual(offline["status"], "ok")
        self.assertEqual(offline["checks"]["models"]["status"], "skipped")

    def test_required_factory_models_reads_live_configs_with_safe_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-live-models-") as td:
            root = Path(td)
            proactive_path = root / "proactive.json"
            thinker_path = root / "thinker-watch.json"
            exp_path = root / "experiments.json"

            proactive_path.write_text(json.dumps({"model": "gemini-live-proactive"}), encoding="utf-8")
            thinker_path.write_text(json.dumps({"stage1_agy_model": "gemini-live-thinker"}), encoding="utf-8")
            exp_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "experiments": [
                            {
                                "id": "exp-active",
                                "dimension": "builder_model",
                                "enabled": True,
                                "variants": [
                                    {"name": "ctrl", "weight": 1, "value": "gemini-exp-ctrl"},
                                    {"name": "treat", "weight": 1, "value": "gemini-exp-treat"},
                                ],
                            },
                            {
                                "id": "exp-disabled",
                                "dimension": "builder_model",
                                "enabled": False,
                                "variants": [
                                    {"name": "off", "weight": 1, "value": "gemini-exp-disabled"},
                                ],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "FACTORY_PROACTIVE_CONFIG": str(proactive_path),
                    "FACTORY_THINKER_WATCH_CONFIG": str(thinker_path),
                    "FACTORY_EXPERIMENTS_CONFIG": str(exp_path),
                },
            ):
                models = aw_mod.required_factory_models()
            self.assertIn("gemini-live-proactive", models)
            self.assertIn("gemini-live-thinker", models)
            self.assertIn("gemini-exp-ctrl", models)
            self.assertIn("gemini-exp-treat", models)
            self.assertNotIn("gemini-exp-disabled", models)

            proactive_path.write_text("{not-json", encoding="utf-8")
            thinker_path.write_text("{not-json", encoding="utf-8")
            exp_path.write_text(json.dumps({"schema_version": 99, "experiments": "bad"}), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "FACTORY_PROACTIVE_CONFIG": str(proactive_path),
                    "FACTORY_THINKER_WATCH_CONFIG": str(thinker_path),
                    "FACTORY_EXPERIMENTS_CONFIG": str(exp_path),
                },
            ):
                fallback_models = aw_mod.required_factory_models()
            self.assertIn(aw_mod.ProactiveConfig().model, fallback_models)
            self.assertIn(aw_mod.ThinkerWatchConfig().stage1_agy_model, fallback_models)
            self.assertIn(aw_mod.MODEL_CEO, fallback_models)

            xdg_dir = root / "xdg"
            factory_dir = xdg_dir / "factory"
            factory_dir.mkdir(parents=True)
            (factory_dir / "proactive.json").write_text(json.dumps({"model": "gemini-xdg-proactive"}), encoding="utf-8")
            (factory_dir / "thinker-watch.json").write_text(
                json.dumps({"stage1_agy_model": "gemini-xdg-thinker"}), encoding="utf-8"
            )
            (factory_dir / "experiments.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "experiments": [
                            {
                                "id": "exp-xdg",
                                "dimension": "builder_model",
                                "enabled": True,
                                "variants": [{"name": "v1", "weight": 1, "value": "gemini-xdg-exp"}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("FACTORY_PROACTIVE_CONFIG", "FACTORY_THINKER_WATCH_CONFIG", "FACTORY_EXPERIMENTS_CONFIG")
            }
            clean_env["XDG_CONFIG_HOME"] = str(xdg_dir)
            with mock.patch.dict(os.environ, clean_env, clear=True):
                xdg_models = aw_mod.required_factory_models()
            self.assertIn("gemini-xdg-proactive", xdg_models)
            self.assertIn("gemini-xdg-thinker", xdg_models)
            self.assertIn("gemini-xdg-exp", xdg_models)

    def test_fallback_osc7577_flags_covers_required_bool_and_current_flags(self) -> None:
        self.assertTrue(aw_mod.REQUIRED_FACTORY_FLAGS.issubset(aw_mod.FALLBACK_OSC7577_FLAGS))
        self.assertTrue(aw_mod.KNOWN_AGY_BOOL_FLAGS.issubset(aw_mod.FALLBACK_OSC7577_FLAGS))
        for flag in (
            "--no-server",
            "--sandbox",
            "--settings",
            "--add-dir",
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
            "--remote-agent",
            "--remote-control",
            "--hub",
            "--hub-port",
        ):
            self.assertIn(flag, aw_mod.FALLBACK_OSC7577_FLAGS)

        with tempfile.TemporaryDirectory(prefix="agy-fallback-flags-") as td:
            missing_repo = Path(td) / "missing-dotfiles"
            missing_home = Path(td) / "missing-home"
            with mock.patch.object(Path, "home", return_value=missing_home):
                known_flags, known_subcmds = aw_mod._load_osc7577_known_sets(missing_repo)
                smoke_res = aw_mod.run_agy_smoke(
                    skip_network=True,
                    host_name="archlinux",
                    dotfiles_repo=missing_repo,
                    which_fn=lambda _b: "/usr/local/bin/agy",
                    run_fn=_make_fake_agy_runner(),
                )
            self.assertTrue(aw_mod.FALLBACK_OSC7577_FLAGS.issubset(known_flags))
            self.assertEqual(known_subcmds, aw_mod.FALLBACK_OSC7577_SUBCOMMANDS)
            self.assertEqual(smoke_res["checks"]["cli_flags"]["status"], "ok")
            self.assertEqual(smoke_res["checks"]["cli_flags"]["new_flags"], [])

    def test_agy_watcher_version_bump_dedupe_auto_fix_resolve_and_upstream(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-test-") as td:
            root = Path(td)
            db_path = root / "state.db"
            dotfiles_dir = root / "dotfiles"
            dotfiles_dir.mkdir()
            ledger = FactoryLedger(db_path=db_path)

            clock = [1000.0]
            current_local_ver = ["1.6.0"]
            smoke_outcome = [{"ok": True, "status": "ok", "host": "archlinux", "version": "1.6.0", "summary": "ok", "failed_checks": [], "warn_checks": []}]
            remote_ver = ["1.6.0"]
            remote_smoke_calls: list[str] = []
            open_beads: list[BeadIssue] = []
            created_calls: list[dict[str, object]] = []
            closed_calls: list[str] = []
            pushed: list[Path] = []
            upstream_payload = [{"version": "1.5.30", "date": "2026-12-12", "url": "/docs/changelog/#1.5.30", "highlights": ["old"]}]

            def fake_create(repo_root, title, **kwargs):
                bid = f"dotfiles-{len(created_calls) + 1}"
                created_calls.append({"id": bid, "title": title, "labels": list(kwargs.get("labels") or ())})
                issue = BeadIssue(
                    id=bid,
                    title=title,
                    status="open",
                    priority=int(kwargs.get("priority", 2)),
                    repo="dotfiles",
                    repo_path=str(repo_root),
                )
                return issue

            def fake_close(_repo_root, issue_id, **kwargs):
                closed_calls.append(issue_id)
                open_beads[:] = [b for b in open_beads if b.id != issue_id]
                return {"closed": True, "id": issue_id}

            def fake_remote_smoke(machine: str):
                remote_smoke_calls.append(machine)
                return {"ok": True, "status": "ok", "host": machine, "version": remote_ver[0], "summary": "ok", "failed_checks": [], "warn_checks": []}

            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="archlinux",
                local_version_fn=lambda: current_local_ver[0],
                local_smoke_fn=lambda **kw: dict(smoke_outcome[0]),
                remote_hosts_fn=lambda: [("bay-claw", remote_ver[0])],
                remote_smoke_fn=fake_remote_smoke,
                upstream_release_fn=lambda _url: dict(upstream_payload[0]),
                list_open_beads_fn=lambda _repo: (open_beads, None),
                create_bead_fn=fake_create,
                close_bead_fn=fake_close,
                dolt_push_fn=lambda repo: (pushed.append(repo) or True),
                now_fn=lambda: clock[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                dotfiles_repo=str(dotfiles_dir),
                local_poll_interval_s=60.0,
                upstream_poll_interval_s=300.0,
                smoke_max_age_s=3600.0,
            )

            res1 = watcher.tick(cfg_override=cfg)
            self.assertTrue(res1["ok"])
            self.assertEqual(len(res1["smokes_run"]), 2)
            self.assertEqual(remote_smoke_calls, ["bay-claw"])
            self.assertEqual(res1["upstream"]["newer"], False)
            self.assertEqual(created_calls, [])

            clock[0] += 120.0
            res2 = watcher.tick(cfg_override=cfg)
            self.assertEqual(res2["smokes_run"], [])

            clock[0] += 120.0
            current_local_ver[0] = "1.7.0"
            smoke_outcome[0] = {
                "ok": False,
                "status": "fail",
                "host": "archlinux",
                "version": "1.7.0",
                "summary": "agy 1.7.0: failed=cli_flags",
                "failed_checks": ["cli_flags"],
                "warn_checks": [],
            }
            res3 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(res3["beads_created"]), 1)
            self.assertEqual(created_calls[0]["id"], "dotfiles-1")
            self.assertIn("auto-factory", created_calls[0]["labels"])
            self.assertEqual(len(pushed), 1)

            clock[0] += 120.0
            res4 = watcher.tick(cfg_override=cfg, run_smoke_now=True)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(res4["beads_created"], [])

            clock[0] += 120.0
            smoke_outcome[0] = {
                "ok": True,
                "status": "ok",
                "host": "archlinux",
                "version": "1.7.0",
                "summary": "agy 1.7.0: all 5 smoke checks passed",
                "failed_checks": [],
                "warn_checks": [],
            }
            res5 = watcher.tick(cfg_override=cfg, run_smoke_now=True)
            self.assertEqual(closed_calls, ["dotfiles-1"])
            self.assertEqual(len(res5["beads_closed"]), 1)
            item = ledger.get_agy_watch_item("agy-smoke:archlinux:1.7.0")
            self.assertIsNotNone(item)
            self.assertEqual(item.status, "resolved")

            clock[0] += 400.0
            upstream_payload[0] = {
                "version": "1.8.0",
                "date": "2026-12-20",
                "url": "/docs/changelog/#1.8.0",
                "highlights": ["New flag"],
            }
            res6 = watcher.tick(cfg_override=cfg)
            self.assertTrue(res6["upstream"]["newer"])
            self.assertEqual(len(res6["beads_created"]), 1)
            self.assertNotIn("auto-factory", created_calls[-1]["labels"])
            self.assertIn("agy-upstream", created_calls[-1]["labels"])

            clock[0] += 400.0
            res7 = watcher.tick(cfg_override=cfg)
            self.assertEqual(res7["beads_created"], [])

    def test_cli_agy_watch_config_and_offline_smoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-cli-") as td:
            root = Path(td)
            cfg_path = root / "agy-watch.json"
            db_path = root / "state.db"

            p_init = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db_path),
                    "agy-watch",
                    "init",
                    "--mode",
                    "auto_fix",
                    "--config",
                    str(cfg_path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            init_doc = json.loads(p_init.stdout)
            self.assertTrue(init_doc["config"]["enabled"])
            self.assertEqual(init_doc["config"]["mode"], "auto_fix")

            p_pause = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "agy-watch", "pause", "--config", str(cfg_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(p_pause.stdout)["paused"])

            p_status = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "agy-watch", "status", "--config", str(cfg_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            st_doc = json.loads(p_status.stdout)
            self.assertTrue(st_doc["config"]["paused"])

            p_smoke = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "agy-smoke", "--skip-network", "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            smoke_doc = json.loads(p_smoke.stdout)
            self.assertEqual(smoke_doc["status"], "ok", smoke_doc)
            self.assertEqual(smoke_doc["checks"]["cli_flags"]["status"], "ok")

    def test_agy_watcher_fail_closed_on_beads_err_close_err_skip_network_and_env_pause(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-edge-") as td:
            root = Path(td)
            cfg_path = root / "agy-watch.json"
            dotfiles_dir = root / "dotfiles"
            dotfiles_dir.mkdir()
            ledger = FactoryLedger(db_path=root / "state.db")

            with mock.patch.dict(os.environ, {"FACTORY_AGY_WATCH_PAUSED": "1"}):
                self.assertTrue(aw_mod.load_agy_watch_config(cfg_path).paused)

            remote_called = [False]
            created_calls: list[str] = []
            beads_err = ["dolt timeout"]
            close_should_fail = [True]
            open_beads: list[BeadIssue] = [
                BeadIssue(id="dotfiles-99", title="[agy-watch] Fix agy 1.7.0 compatibility (cli_flags) on archlinux", status="open", repo="dotfiles")
            ]

            def fake_create(repo_root, title, **kwargs):
                created_calls.append(title)
                return BeadIssue(id="dotfiles-dup", title=title, status="open", repo="dotfiles")

            def fake_close(_repo_root, issue_id, **kwargs):
                if close_should_fail[0]:
                    raise RuntimeError("dolt busy")
                open_beads.clear()
                return {"closed": True, "id": issue_id}

            smoke_state = [{"ok": False, "status": "fail", "host": "archlinux", "version": "1.7.0", "summary": "fail", "failed_checks": ["cli_flags"], "warn_checks": []}]
            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="archlinux",
                local_version_fn=lambda: "1.7.0",
                local_smoke_fn=lambda **kw: dict(smoke_state[0]),
                remote_hosts_fn=lambda: (remote_called.__setitem__(0, True) or [("bay-claw", "1.7.0")]),
                remote_smoke_fn=lambda m: {"ok": True, "status": "ok", "host": m, "version": "1.7.0"},
                list_open_beads_fn=lambda _r: ([], beads_err[0]) if beads_err[0] else (list(open_beads), None),
                create_bead_fn=fake_create,
                close_bead_fn=fake_close,
                dolt_push_fn=lambda _r: True,
                now_fn=lambda: 2000.0,
            )
            cfg = aw_mod.AgyWatchConfig(enabled=True, mode="auto_fix", dotfiles_repo=str(dotfiles_dir))

            ledger.upsert_agy_watch_item(
                "agy-smoke:archlinux:1.7.0",
                source_type="agy_local_smoke",
                host="archlinux",
                version="1.7.0",
                status="open",
                bead_id="dotfiles-99",
                repo_root=str(dotfiles_dir),
            )
            res_err = watcher.tick(cfg_override=cfg, force=True, skip_network=True)
            self.assertFalse(remote_called[0])
            self.assertEqual(created_calls, [])
            self.assertEqual(res_err["beads_created"], [])

            smoke_state[0] = {"ok": True, "status": "ok", "host": "archlinux", "version": "1.7.0", "summary": "ok", "failed_checks": [], "warn_checks": []}
            beads_err[0] = ""
            watcher.tick(cfg_override=cfg, force=True, skip_network=True)
            still_open = ledger.get_agy_watch_item("agy-smoke:archlinux:1.7.0")
            self.assertIsNotNone(still_open)
            self.assertEqual(still_open.status, "open")

            close_should_fail[0] = False
            watcher.tick(cfg_override=cfg, force=True, skip_network=True)
            resolved = ledger.get_agy_watch_item("agy-smoke:archlinux:1.7.0")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.status, "resolved")

    def test_run_agy_smoke_strips_antigravity_env_vars(self) -> None:
        observed_envs: list[tuple[str, dict[str, str]]] = []
        base_runner = _make_fake_agy_runner()

        def recording_runner(cmd, **kwargs):
            env = dict(kwargs.get("env") or {})
            sub = "--print" if "--print" in cmd else (cmd[1] if len(cmd) > 1 else "")
            observed_envs.append((sub, env))
            return base_runner(cmd, **kwargs)

        with tempfile.TemporaryDirectory(prefix="agy-smoke-env-") as td, mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:42424",
                "ANTIGRAVITY_PARENT_PID": "99999",
                "DISPLAY": ":0",
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_CURRENT_DESKTOP": "COSMIC",
                "DESKTOP_SESSION": "cosmic",
                "BROWSER": "firefox",
                "REGULAR_KEEP_VAR": "keep-me",
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ), mock.patch.object(
            aw_mod,
            "apply_agy_proxy_env",
            side_effect=lambda env, **_kw: {**dict(env), "HTTPS_PROXY": "http://127.0.0.1:10809"},
        ):
            res = aw_mod.run_agy_smoke(
                host_name="archlinux",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=recording_runner,
            )

        self.assertEqual(res["status"], "ok", res)
        self.assertEqual([sub for sub, _ in observed_envs], ["--version", "--help", "models", "--print"])
        for sub, env in observed_envs:
            ag_keys = [k for k in env if k.startswith("ANTIGRAVITY_")]
            self.assertEqual(ag_keys, [], f"ANTIGRAVITY_* leaked to {sub}: {ag_keys}")
            for gui_key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP", "DESKTOP_SESSION"):
                self.assertNotIn(gui_key, env, f"{gui_key} leaked to {sub}")
            self.assertEqual(env.get("BROWSER"), "/bin/false", f"Missing BROWSER=/bin/false in {sub}")
            self.assertEqual(env.get("REGULAR_KEEP_VAR"), "keep-me", f"Missing REGULAR_KEEP_VAR in {sub}")
            if sub in ("models", "--print"):
                self.assertEqual(env.get("HTTPS_PROXY"), "http://127.0.0.1:10809", f"Missing proxy in {sub}")

    def test_run_agy_smoke_models_bounded_timeout_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-retry-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            def run_with_models_sequence(outcomes: list[object]):
                base_runner = _make_fake_agy_runner()
                calls = [0]

                def seq_runner(cmd, **kwargs):
                    if len(cmd) >= 2 and cmd[1] == "models":
                        idx = calls[0]
                        calls[0] += 1
                        outcome = outcomes[idx]
                        if isinstance(outcome, BaseException):
                            raise outcome
                        return outcome
                    return base_runner(cmd, **kwargs)

                res = aw_mod.run_agy_smoke(
                    host_name="archlinux",
                    dotfiles_repo=REPO_ROOT,
                    which_fn=lambda _b: "/usr/local/bin/agy",
                    run_fn=seq_runner,
                )
                return res, calls[0]

            # 1) Non-zero timeout on attempt 1 -> succeeds on attempt 2
            res_nz_ok, calls_nz_ok = run_with_models_sequence(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr="Error: timed out waiting for available models"),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(calls_nz_ok, 2)
            self.assertEqual(res_nz_ok["checks"]["models"]["status"], "ok")
            self.assertEqual(res_nz_ok["checks"]["models"]["attempts"], 2)
            self.assertEqual(res_nz_ok["status"], "ok")

            # 2) TimeoutExpired on attempt 1 -> succeeds on attempt 2
            res_exc_ok, calls_exc_ok = run_with_models_sequence(
                [
                    subprocess.TimeoutExpired(["agy", "models"], 45.0),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(calls_exc_ok, 2)
            self.assertEqual(res_exc_ok["checks"]["models"]["status"], "ok")
            self.assertEqual(res_exc_ok["checks"]["models"]["attempts"], 2)

            # 3) Both attempts time out -> stops after 2 attempts with warn
            res_both_to, calls_both_to = run_with_models_sequence(
                [
                    subprocess.TimeoutExpired(["agy", "models"], 45.0),
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr="Error: timed out waiting for available models"),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(calls_both_to, 2)
            self.assertEqual(res_both_to["checks"]["models"]["status"], "warn")
            self.assertEqual(res_both_to["checks"]["models"]["attempts"], 2)
            self.assertIn("timed out", res_both_to["checks"]["models"]["error"])

            # 4) Non-timeout failure does NOT retry
            res_non_to, calls_non_to = run_with_models_sequence(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr="Error: authentication required"),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(calls_non_to, 1)
            self.assertEqual(res_non_to["checks"]["models"]["status"], "warn")
            self.assertEqual(res_non_to["checks"]["models"]["attempts"], 1)
            self.assertEqual(res_non_to["checks"]["models"]["returncode"], 1)

            # 5) Immediate success records attempts == 1
            res_fast_ok, calls_fast_ok = run_with_models_sequence(
                [subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr="")]
            )
            self.assertEqual(calls_fast_ok, 1)
            self.assertEqual(res_fast_ok["checks"]["models"]["status"], "ok")
            self.assertEqual(res_fast_ok["checks"]["models"]["attempts"], 1)

    def test_run_agy_smoke_warns_on_transient_model_and_tls_timeout_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-tls-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            recovered_log = (
                'W1221 16:40:11.376 1 model_config_manager.go:107] Failed to resolve model flag gemini-4-neon-high: '
                'model gemini-4-neon-high is not recognized as a known model or custom model in settings\n'
                'W1221 16:40:11.376 226 cache.go:303] Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": '
                'net/http: TLS handshake timeout\n'
                f'I1221 16:40:24.575 223 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label="Gemini Neon (High)"\n'
                f'I1221 16:40:24.576 173 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n'
            )
            warn_res = aw_mod.run_agy_smoke(
                host_name="bay-claw",
                model="gemini-4-neon-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=recovered_log),
            )
            self.assertEqual(warn_res["status"], "warn")
            self.assertEqual(warn_res["failed_checks"], [])
            self.assertEqual(warn_res["warn_checks"], ["cli_log_markers"])
            cli_markers = warn_res["checks"]["cli_log_markers"]
            self.assertEqual(cli_markers["status"], "warn")
            self.assertTrue(cli_markers["model_propagated"])
            self.assertEqual(cli_markers["log_errors"], [])
            self.assertEqual(len(cli_markers["transient_model_errors"]), 1)
            self.assertEqual(len(cli_markers["network_timeouts"]), 1)

            stuck_log = (
                'W1221 16:40:11.376 1 model_config_manager.go:107] Failed to resolve model flag gemini-4-neon-high: '
                'model gemini-4-neon-high is not recognized as a known model or custom model in settings\n'
                f'I1221 16:40:24.576 173 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n'
            )
            fail_res = aw_mod.run_agy_smoke(
                host_name="bay-claw",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=stuck_log),
            )
            self.assertEqual(fail_res["status"], "fail")
            self.assertEqual(fail_res["failed_checks"], ["cli_log_markers"])
            self.assertEqual(len(fail_res["checks"]["cli_log_markers"]["log_errors"]), 1)
            self.assertEqual(fail_res["checks"]["cli_log_markers"]["transient_model_errors"], [])

            timeout_only_log = (
                '2026/12/21 16:40:11 FetchAvailableModels failed: failed to get load code assist response\n'
                f'I1221 16:40:24.575 223 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label="Gemini Helium (High)"\n'
                f'I1221 16:40:24.576 173 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n'
            )
            timeout_res = aw_mod.run_agy_smoke(
                host_name="bay-claw",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=timeout_only_log),
            )
            self.assertEqual(timeout_res["status"], "warn")
            self.assertEqual(timeout_res["warn_checks"], ["cli_log_markers"])
            self.assertEqual(timeout_res["checks"]["cli_log_markers"]["transient_model_errors"], [])
            self.assertEqual(len(timeout_res["checks"]["cli_log_markers"]["network_timeouts"]), 1)

            stderr_warn_res = aw_mod.run_agy_smoke(
                host_name="bay-claw",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(print_stderr="net/http: TLS handshake timeout\n"),
            )
            self.assertEqual(stderr_warn_res["status"], "warn")
            self.assertEqual(stderr_warn_res["checks"]["print_stream_and_hook"]["status"], "warn")
            self.assertEqual(len(stderr_warn_res["checks"]["print_stream_and_hook"]["warnings"]), 1)

            clean_res = aw_mod.run_agy_smoke(
                host_name="bay-claw",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(),
            )
            self.assertEqual(clean_res["status"], "ok")
            self.assertEqual(clean_res["checks"]["cli_log_markers"]["transient_model_errors"], [])
            self.assertEqual(clean_res["checks"]["cli_log_markers"]["network_timeouts"], [])

    def test_run_agy_smoke_fails_on_model_mismatch_and_permanent_flag_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-mm-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            mismatch_log = (
                f'I1222 10:15:00.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label="Gemini Neon (High)"\n'
                f'I1222 10:15:01.000 1 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n'
            )
            mm_res = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=mismatch_log),
            )
            self.assertEqual(mm_res["status"], "fail")
            self.assertEqual(mm_res["failed_checks"], ["cli_log_markers"])
            self.assertTrue(mm_res["checks"]["cli_log_markers"]["model_mismatch"])
            self.assertEqual(mm_res["checks"]["cli_log_markers"]["propagated_model_label"], "Gemini Neon (High)")

            perm_fail_log = (
                "W1222 10:15:10.000 1 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 10:15:20.000 1 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                f"I1222 10:15:25.000 1 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n"
            )
            pf_res = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=perm_fail_log),
            )
            self.assertEqual(pf_res["status"], "fail")
            self.assertTrue(pf_res["checks"]["cli_log_markers"]["model_permanently_failed"])
            self.assertEqual(pf_res["checks"]["cli_log_markers"]["model_flag_failed"], 2)

    def test_watcher_tracks_version_upgrade_and_files_auto_factory_bead_on_startup_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-se-") as td:
            root = Path(td)
            ledger = FactoryLedger(db_path=root / "state.db")
            repo = root / "dotfiles"
            repo.mkdir()

            now_val = [10_000.0]
            current_ver = ["1.6.1"]
            open_beads: list[BeadIssue] = []
            created_calls: list[dict[str, object]] = []
            dolt_pushes: list[Path] = []

            def fake_smoke(**kwargs):
                ver = current_ver[0]
                return {
                    "ok": True,
                    "status": "ok",
                    "host": kwargs.get("host_name") or "bay-claw",
                    "version": ver,
                    "failed_checks": [],
                    "warn_checks": [],
                    "summary": f"agy {ver}: all 5 smoke checks passed",
                }

            def fake_create(repo_root, title, **kwargs):
                bid = f"dotfiles-se-{len(created_calls) + 1}"
                created_calls.append({"repo_root": repo_root, "title": title, **kwargs})
                return BeadIssue(id=bid, title=title, status="open", priority=kwargs.get("priority", 1))

            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="bay-claw",
                local_version_fn=lambda: current_ver[0],
                local_smoke_fn=fake_smoke,
                list_open_beads_fn=lambda _r: (list(open_beads), None),
                create_bead_fn=fake_create,
                dolt_push_fn=lambda r: (dolt_pushes.append(r) or True),
                now_fn=lambda: now_val[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                dotfiles_repo=str(repo),
                check_upstream=False,
                check_fleet=False,
                startup_error_window_s=3600.0,
                startup_error_unrecovered_threshold=1,
                startup_error_burst_threshold=3,
                startup_error_post_upgrade_burst_threshold=2,
            )

            # Tick 1: baseline 1.6.1
            r1 = watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["version_changes"], [])
            self.assertEqual(created_calls, [])

            # Upgrade to 1.6.2 -> records agy_version_changed event + version_changed_at
            now_val[0] += 400.0
            current_ver[0] = "1.6.2"
            r2 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(r2["version_changes"]), 1)
            self.assertEqual(r2["version_changes"][0]["previous_version"], "1.6.1")
            self.assertEqual(r2["version_changes"][0]["version"], "1.6.2")
            ver_events = ledger.list_events(kind="agy_version_changed")
            self.assertEqual(len(ver_events), 1)
            state_item = ledger.get_agy_watch_item("agy-host-state:bay-claw")
            self.assertIsNotNone(state_item)
            self.assertEqual(state_item.meta.get("version_changed_at"), now_val[0])

            # Record 1 auto-recovered model_permanently_failed -> below post-upgrade burst threshold (2)
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="bay-claw",
                agy_version="1.6.2",
                lane_id="lane-1",
                role="brain",
                expected_model="gemini-helium-high",
                model_flag_failed=2,
                recovered=True,
                excerpt="Failed to resolve model flag gemini-helium-high",
                now=now_val[0] + 10.0,
            )
            now_val[0] += 400.0
            r3 = watcher.tick(cfg_override=cfg)
            self.assertEqual(created_calls, [])
            self.assertEqual(r3["startup_error_alerts"], [])

            # Record 2nd auto-recovered error within post-upgrade window -> hits post-upgrade burst threshold (2)!
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="bay-claw",
                agy_version="1.6.2",
                lane_id="lane-2",
                role="build",
                expected_model="gemini-helium-high",
                model_flag_failed=2,
                recovered=True,
                excerpt="Failed to resolve model flag gemini-helium-high",
                now=now_val[0] + 5.0,
            )
            now_val[0] += 400.0
            r4 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(len(r4["startup_error_alerts"]), 1)
            self.assertTrue(r4["startup_error_alerts"][0]["version_changed_recently"])
            self.assertEqual(r4["startup_error_alerts"][0]["auto_spawn"], True)
            self.assertIn("auto-factory", created_calls[0]["labels"])
            self.assertIn("agy-startup-error", created_calls[0]["labels"])
            self.assertIn("1.6.1", created_calls[0]["description"])
            self.assertEqual(len(dolt_pushes), 1)
            bead1_id = r4["beads_created"][0]["bead_id"]
            open_beads.append(BeadIssue(id=bead1_id, title=str(created_calls[0]["title"]), status="open", priority=1))

            # Tick 5: open bead exists -> deduped, no duplicate bead created
            now_val[0] += 400.0
            r5 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(r5["beads_created"], [])

            # Simulate closing the bead in Beads -> marks agy_watch_item resolved & does NOT re-file on old errors
            open_beads.clear()
            now_val[0] += 400.0
            r6 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 1)
            resolved_item = ledger.get_agy_watch_item("agy-startup-error:bay-claw:1.6.2:model_permanently_failed")
            self.assertIsNotNone(resolved_item)
            self.assertEqual(resolved_item.status, "resolved")

            # New unrecovered error AFTER resolution -> re-arms and files a fresh auto-factory bead immediately
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="bay-claw",
                agy_version="1.6.2",
                lane_id="lane-3",
                role="brain",
                expected_model="gemini-helium-high",
                recovered=False,
                excerpt="plan model not specified",
                now=now_val[0] + 10.0,
            )
            now_val[0] += 400.0
            r7 = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 2)
            self.assertEqual(r7["beads_created"][0]["unrecovered_count"], 1)

    def test_fleet_snapshot_roundtrips_agy_startup_errors_and_cli_errors_command(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-fleet-se-") as td:
            db_path = Path(td) / "state.db"
            ledger = FactoryLedger(db_path=db_path)
            now_ts = 1_800_000_000.0
            ledger.record_agy_startup_error(
                error_kind="model_mismatch",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="kube-lvl47-1",
                issue_id="kube-1",
                repo_name="kube-lvl47",
                stage="plan",
                role="brain",
                pane_id="p1",
                expected_model="gemini-helium-high",
                propagated_model_label="Gemini Neon (High)",
                recovered=False,
                log_path="/tmp/cli-1.log",
                excerpt='Propagated model to LS label="Gemini Neon (High)"',
                now=now_ts,
            )
            raw_snap = fleet_mod.build_local_snapshot(
                ledger,
                cfg=fleet_mod.FleetConfig(role="worker", host_name="archlinux"),
                include_beads=False,
                include_tokens=False,
                include_skills=False,
                now=now_ts + 5.0,
            )
            self.assertEqual(len(raw_snap["agy_startup_errors"]), 1)
            snap = fleet_mod.deserialize_remote_snapshot("archlinux", raw_snap)
            self.assertEqual(len(snap.agy_startup_errors), 1)
            self.assertEqual(snap.agy_startup_errors[0].error_kind, "model_mismatch")
            self.assertEqual(snap.agy_startup_errors[0].propagated_model_label, "Gemini Neon (High)")
            self.assertEqual(snap.summary_dict()["agy_startup_errors"], 1)
            self.assertIn("agy_version", snap.summary_dict())

            proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "agy-watch", "errors", "--since-hours", "0", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["total"], 1)
            self.assertEqual(out["unrecovered"], 1)
            self.assertEqual(out["by_kind"], {"model_mismatch": 1})
            self.assertEqual(out["by_version"], {"1.6.2": 1})

    def test_bootstrap_log_status_returns_log_path_and_excerpt(self) -> None:
        from lib.herdr_backends import _agy_log_bootstrap_status

        with tempfile.TemporaryDirectory(prefix="agy-log-ex-") as td:
            log_file = Path(td) / "cli-test.log"
            log_file.write_text(
                "I1222 10:15:00.000 1 main.go:1] starting\n"
                "W1222 10:15:10.000 1 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 10:15:20.000 1 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                f"I1222 10:15:25.000 1 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n",
                encoding="utf-8",
            )
            st = _agy_log_bootstrap_status(log_file, require_model=True, expected_model="gemini-helium-high")
            self.assertEqual(st["log_path"], str(log_file))
            self.assertTrue(st["model_permanently_failed"])
            self.assertIn("Failed to resolve model flag gemini-helium-high", st["excerpt"])
            self.assertLessEqual(len(st["excerpt"]), 500)

    def test_startup_error_edge_cases_readonly_rearm_since_zero_signal_dedupe_and_views(self) -> None:
        import sqlite3
        from lib import dashboard as dash_mod
        from lib import hq_snapshot as hq_mod
        from lib.ledger import EventRecord

        with tempfile.TemporaryDirectory(prefix="agy-edge-") as td:
            root = Path(td)
            # 1) read_only=True on a pre-migration DB without agy_startup_errors table returns [] cleanly
            ro_db = root / "old.db"
            conn = sqlite3.connect(str(ro_db))
            conn.execute("CREATE TABLE lanes (lane_id TEXT PRIMARY KEY)")
            conn.commit()
            conn.close()
            ro_ledger = FactoryLedger(db_path=ro_db, read_only=True)
            self.assertEqual(ro_ledger.list_agy_startup_errors(), [])

            # 2) --since-hours 0 returns records older than 24h
            db_path = root / "state.db"
            ledger = FactoryLedger(db_path=db_path)
            old_ts = 1_600_000_000.0
            rec = ledger.record_agy_startup_error(
                error_kind="auto_mode_missing",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="lane-old",
                role="brain",
                recovered=False,
                now=old_ts,
            )
            proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "agy-watch", "errors", "--since-hours", "0", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["total"], 1)
            self.assertEqual(out["by_kind"], {"auto_mode_missing": 1})

            # 3) Re-arming when create_bead fails clears stale closed bead_id and retries on next tick without spamming signals
            rearm_ledger = FactoryLedger(db_path=root / "rearm.db")
            repo = root / "dotfiles"
            repo.mkdir()
            now_val = [20_000.0]
            open_beads: list[BeadIssue] = []
            fail_create = [False]
            created_ids: list[str] = []

            def fake_create(_repo, title, **kwargs):
                if fail_create[0]:
                    raise RuntimeError("transient bd failure")
                bid = f"dotfiles-rearm-{len(created_ids) + 1}"
                created_ids.append(bid)
                return BeadIssue(id=bid, title=title, status="open", priority=1)

            watcher = aw_mod.AgyWatcher(
                rearm_ledger,
                host_name="bay-claw",
                local_version_fn=lambda: "1.6.2",
                local_smoke_fn=lambda **kw: {
                    "ok": True,
                    "status": "ok",
                    "host": kw.get("host_name") or "bay-claw",
                    "version": "1.6.2",
                    "failed_checks": [],
                    "warn_checks": [],
                    "summary": "agy 1.6.2: all 5 smoke checks passed",
                },
                list_open_beads_fn=lambda _r: (list(open_beads), None),
                create_bead_fn=fake_create,
                dolt_push_fn=lambda _r: True,
                now_fn=lambda: now_val[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                dotfiles_repo=str(repo),
                check_upstream=False,
                check_fleet=False,
            )
            rearm_ledger.record_agy_startup_error(
                error_kind="model_mismatch",
                machine="bay-claw",
                agy_version="1.6.2",
                lane_id="l1",
                recovered=False,
                now=now_val[0] - 10.0,
            )
            r1 = watcher.tick(cfg_override=cfg, force=True)
            self.assertEqual(len(created_ids), 1)
            open_beads.append(BeadIssue(id=created_ids[0], title="t", status="open", priority=1))
            sig_count_1 = len(rearm_ledger.list_events(kind="agy_watch_signal"))

            # Unchanged tick does NOT spam agy_watch_signal
            now_val[0] += 400.0
            watcher.tick(cfg_override=cfg)
            self.assertEqual(len(rearm_ledger.list_events(kind="agy_watch_signal")), sig_count_1)

            # Close bead -> resolves item
            open_beads.clear()
            now_val[0] += 400.0
            watcher.tick(cfg_override=cfg)
            self.assertEqual(rearm_ledger.get_agy_watch_item("agy-startup-error:bay-claw:1.6.2:model_mismatch").status, "resolved")

            # New error + create_bead fails -> stale bead_id must be cleared so next tick retries instead of auto-resolving
            rearm_ledger.record_agy_startup_error(
                error_kind="model_mismatch",
                machine="bay-claw",
                agy_version="1.6.2",
                lane_id="l2",
                recovered=False,
                now=now_val[0] + 10.0,
            )
            fail_create[0] = True
            now_val[0] += 400.0
            r_fail = watcher.tick(cfg_override=cfg)
            self.assertFalse(r_fail["ok"])
            rearmed = rearm_ledger.get_agy_watch_item("agy-startup-error:bay-claw:1.6.2:model_mismatch")
            self.assertEqual(rearmed.status, "open")
            self.assertEqual(rearmed.bead_id, "")

            # Next tick create_bead succeeds -> files fresh bead!
            fail_create[0] = False
            now_val[0] += 400.0
            r_retry = watcher.tick(cfg_override=cfg)
            self.assertTrue(r_retry["ok"])
            self.assertEqual(len(created_ids), 2)

            # 4) dashboard.summarize_event & hq_snapshot.build_hq_snapshot surface new agy_watch data
            ev_v = EventRecord(id=1, lane_id=None, kind="agy_version_changed", payload={"host": "archlinux", "previous_version": "1.6.1", "version": "1.6.2"}, created_at=now_val[0])
            txt, style = dash_mod.summarize_event(ev_v)
            self.assertIn("1.6.1→1.6.2", txt)
            self.assertEqual(style, "warn")

            snap = hq_mod.build_hq_snapshot(
                beads_snapshot={},
                lanes=[],
                releases=[],
                events=[],
                alerts=[],
                stats_report=None,
                agy_watch_items=rearm_ledger.list_agy_watch_items(),
                agy_startup_errors=[rec],
                now=old_ts + 60.0,
            )
            self.assertEqual(snap["agy_watch"]["startup_errors_24h"]["total"], 1)
            self.assertEqual(len(snap["agy_watch"]["host_states"]), 1)

    def test_run_agy_smoke_surfaces_eligibility_eof_and_retries_models_on_eof(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-eof-") as td, mock.patch.dict(
            os.environ,
            {"HOME": td, "XDG_CONFIG_HOME": str(Path(td) / ".config")},
            clear=False,
        ):
            eof_log = (
                'W1222 11:10:01.100 100 cache.go:303] Eligibility check failed: '
                'Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n'
                f'I1222 11:10:05.575 223 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label="Gemini Helium (High)"\n'
                f'I1222 11:10:05.576 173 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n'
            )
            eof_res = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=eof_log),
            )
            self.assertEqual(eof_res["status"], "warn")
            cli_markers = eof_res["checks"]["cli_log_markers"]
            self.assertEqual(cli_markers["status"], "warn")
            self.assertEqual(len(cli_markers["eligibility_errors"]), 1)
            self.assertEqual(len(cli_markers["network_timeouts"]), 1)

            stderr_eof = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(
                    print_stderr='Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n'
                ),
            )
            self.assertEqual(stderr_eof["checks"]["print_stream_and_hook"]["status"], "warn")
            self.assertEqual(len(stderr_eof["checks"]["print_stream_and_hook"]["warnings"]), 1)

            base_runner = _make_fake_agy_runner()
            models_calls = {"n": 0}

            def flaky_models_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if len(cmd) >= 2 and cmd[1] == "models":
                    models_calls["n"] += 1
                    if models_calls["n"] == 1:
                        return subprocess.CompletedProcess(
                            cmd,
                            1,
                            stdout="",
                            stderr='Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n',
                        )
                return base_runner(cmd, **kwargs)

            retry_res = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=flaky_models_runner,
            )
            self.assertEqual(models_calls["n"], 2)
            self.assertEqual(retry_res["checks"]["models"]["status"], "ok")

    def test_watcher_suppresses_bead_filing_on_network_transient_startup_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-net-") as td:
            root = Path(td)
            ledger = FactoryLedger(db_path=root / "state.db")
            repo = root / "dotfiles"
            repo.mkdir()
            now_val = [20_000.0]
            open_beads: list[BeadIssue] = []
            created_calls: list[dict[str, object]] = []

            def fake_create(repo_root, title, **kwargs):
                bid = f"dotfiles-net-{len(created_calls) + 1}"
                created_calls.append({"repo_root": repo_root, "title": title, **kwargs})
                return BeadIssue(id=bid, title=title, status="open", priority=kwargs.get("priority", 1))

            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="archlinux",
                local_version_fn=lambda: "1.6.2",
                local_smoke_fn=lambda **kw: {
                    "ok": True,
                    "status": "ok",
                    "host": "archlinux",
                    "version": "1.6.2",
                    "failed_checks": [],
                    "warn_checks": [],
                    "summary": "ok",
                },
                list_open_beads_fn=lambda _r: (list(open_beads), None),
                create_bead_fn=fake_create,
                dolt_push_fn=lambda _r: True,
                now_fn=lambda: now_val[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                dotfiles_repo=str(repo),
                check_upstream=False,
                check_fleet=False,
                startup_error_window_s=3600.0,
                startup_error_unrecovered_threshold=1,
                startup_error_burst_threshold=3,
                startup_error_post_upgrade_burst_threshold=2,
            )

            # 1) Legacy worker-style model_permanently_failed with network_timeouts=76..117 -> warn only, no bead
            for idx, nt in enumerate((117, 85, 113, 76)):
                ledger.record_agy_startup_error(
                    error_kind="model_permanently_failed",
                    machine="archlinux",
                    agy_version="1.6.2",
                    lane_id=f"kube-lane-{idx}",
                    role="build",
                    expected_model="gemini-helium-high",
                    model_flag_failed=2,
                    network_timeouts=nt,
                    recovered=(idx >= 2),
                    now=now_val[0] - 100.0 + idx,
                )
            # Also explicit network_timeout and eligibility_network_error
            ledger.record_agy_startup_error(
                error_kind="network_timeout",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="kube-net-1",
                role="brain",
                network_timeouts=50,
                recovered=False,
                now=now_val[0] - 50.0,
            )
            ledger.record_agy_startup_error(
                error_kind="eligibility_network_error",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="kube-elig-1",
                role="brain",
                network_timeouts=1,
                recovered=False,
                now=now_val[0] - 40.0,
            )

            r1 = watcher.tick(cfg_override=cfg, force=True)
            self.assertEqual(created_calls, [])
            self.assertEqual(r1["beads_created"], [])
            by_kind = {a["error_kind"]: a for a in r1["startup_error_alerts"]}
            self.assertEqual(set(by_kind), {"model_permanently_failed", "network_timeout", "eligibility_network_error"})
            for alert in by_kind.values():
                self.assertTrue(alert["network_transient"])
                self.assertFalse(alert["auto_spawn"])
                self.assertEqual(alert["bead_id"], "")
            warn_item = ledger.get_agy_watch_item("agy-startup-error:archlinux:1.6.2:model_permanently_failed")
            self.assertIsNotNone(warn_item)
            self.assertEqual(warn_item.status, "warn")
            self.assertEqual(warn_item.bead_id, "")

            # 2) Window clears -> status="warn" items auto-resolve
            now_val[0] += 4000.0
            watcher.tick(cfg_override=cfg)
            for kind in ("model_permanently_failed", "network_timeout", "eligibility_network_error"):
                item = ledger.get_agy_watch_item(f"agy-startup-error:archlinux:1.6.2:{kind}")
                self.assertIsNotNone(item)
                self.assertEqual(item.status, "resolved")
                self.assertEqual(item.meta.get("resolved_by"), "window_cleared")

            # 3) Mixed group: 2 network_timeouts>0 (recovered=False) + 1 recovered clean -> below thresholds (0 unrec, 1 total)
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="mix-net-1",
                role="build",
                model_flag_failed=2,
                network_timeouts=90,
                recovered=False,
                now=now_val[0] - 10.0,
            )
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="mix-net-2",
                role="build",
                model_flag_failed=2,
                network_timeouts=80,
                recovered=False,
                now=now_val[0] - 9.0,
            )
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="mix-clean-1",
                role="build",
                model_flag_failed=2,
                network_timeouts=0,
                recovered=True,
                now=now_val[0] - 8.0,
            )
            now_val[0] += 400.0
            r_mix_below = watcher.tick(cfg_override=cfg)
            self.assertEqual(created_calls, [])
            self.assertEqual(r_mix_below["startup_error_alerts"], [])

            # 4) Clean unrecovered model_permanently_failed + model_mismatch (even with network_timeouts>0) DO file P1 beads
            ledger.record_agy_startup_error(
                error_kind="model_permanently_failed",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="clean-unrec",
                role="build",
                model_flag_failed=2,
                network_timeouts=0,
                recovered=False,
                now=now_val[0] - 5.0,
            )
            ledger.record_agy_startup_error(
                error_kind="model_mismatch",
                machine="archlinux",
                agy_version="1.6.2",
                lane_id="mismatch-with-tls",
                role="brain",
                network_timeouts=42,
                recovered=False,
                now=now_val[0] - 4.0,
            )
            now_val[0] += 400.0
            r_action = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 2)
            created_kinds = {b["error_kind"] for b in r_action["beads_created"]}
            self.assertEqual(created_kinds, {"model_permanently_failed", "model_mismatch"})
            for call in created_calls:
                self.assertEqual(call["priority"], 1)
                self.assertIn("auto-factory", call["labels"])

    def test_run_agy_smoke_retries_network_induced_print_and_warns_not_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-net-retry-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            net_perm_log = (
                "W1222 17:38:01.000 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 17:38:02.000 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                'W1222 17:38:03.000 1302 cache.go:303] Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": net/http: TLS handshake timeout\n'
            )
            ok_log = (
                f'I1222 17:39:00.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label="Gemini Helium (High)"\n'
                f"I1222 17:39:01.000 1 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n"
            )
            clean_perm_log = (
                "W1222 17:38:01.000 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 17:38:02.000 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                f"I1222 17:38:05.000 1 experiment_manager.go:118] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n"
            )

            # 1) Attempt 1 hits network-induced model_permanently_failed, attempt 2 succeeds -> ok with attempts=2
            calls1 = {"n": 0, "logs": []}
            runner_a = _make_fake_agy_runner(log_text=net_perm_log)
            runner_b = _make_fake_agy_runner(log_text=ok_log)

            def flaky_print_runner(cmd, **kwargs):
                if "--print" in cmd:
                    calls1["n"] += 1
                    idx = cmd.index("--log-file")
                    calls1["logs"].append(Path(cmd[idx + 1]).name)
                    return runner_a(cmd, **kwargs) if calls1["n"] == 1 else runner_b(cmd, **kwargs)
                return runner_b(cmd, **kwargs)

            res_recovered = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=flaky_print_runner,
            )
            self.assertEqual(calls1["n"], 2)
            self.assertEqual(calls1["logs"], ["smoke-cli-attempt1.log", "smoke-cli-attempt2.log"])
            self.assertEqual(res_recovered["status"], "ok")
            self.assertEqual(res_recovered["checks"]["print_stream_and_hook"]["attempts"], 2)

            # 2) Persistent network-induced model_permanently_failed across both attempts -> warn, network_induced=True
            calls2 = {"n": 0}
            runner_net = _make_fake_agy_runner(log_text=net_perm_log)

            def always_net_runner(cmd, **kwargs):
                if "--print" in cmd:
                    calls2["n"] += 1
                return runner_net(cmd, **kwargs)

            res_persist_net = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=always_net_runner,
            )
            self.assertEqual(calls2["n"], 2)
            self.assertEqual(res_persist_net["status"], "warn")
            self.assertEqual(res_persist_net["failed_checks"], [])
            cli_net = res_persist_net["checks"]["cli_log_markers"]
            self.assertEqual(cli_net["status"], "warn")
            self.assertTrue(cli_net["model_permanently_failed"])
            self.assertTrue(cli_net["network_induced"])

            # 3) Clean model_permanently_failed (0 network timeouts) -> NOT retried, stays fail
            calls3 = {"n": 0}
            runner_clean_perm = _make_fake_agy_runner(log_text=clean_perm_log)

            def clean_perm_runner(cmd, **kwargs):
                if "--print" in cmd:
                    calls3["n"] += 1
                return runner_clean_perm(cmd, **kwargs)

            res_clean_perm = aw_mod.run_agy_smoke(
                host_name="archlinux",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=clean_perm_runner,
            )
            self.assertEqual(calls3["n"], 1)
            self.assertEqual(res_clean_perm["status"], "fail")
            self.assertEqual(res_clean_perm["failed_checks"], ["cli_log_markers"])
            self.assertFalse(res_clean_perm["checks"]["cli_log_markers"]["network_induced"])

    def test_run_agy_smoke_auth_failure_does_not_retry_and_silent_auth_ok_passes(self) -> None:
        auth_fail_log = (
            "I1226 14:35:59.917929 1 printmode.go:430] Print mode: not authenticated, trying silent auth\n"
            "W1226 14:35:59.918858 237 composite_token_storage.go:987] Failed to load stored token from keyring, falling back to file: The name is not activatable\n"
            "I1226 14:35:59.918899 1 printmode.go:436] Print mode: silent auth failed\n"
            "I1226 14:35:59.918905 1 printmode.go:453] Print mode: triggering interactive OAuth\n"
            "I1226 14:35:59.918917 1 browser.go:58] consumerOAuth: starting OAuth flow\n"
        )
        auth_ok_log = (
            "I1226 14:45:22.868282 1 printmode.go:430] Print mode: not authenticated, trying silent auth\n"
            "I1226 14:45:27.539835 1 printmode.go:432] Print mode: silent auth succeeded\n"
            "I1226 14:45:29.042234 226 experiment_manager.go:118] Experiments refreshed after login\n"
            "I1226 14:45:29.042234 226 model_resolver.go:99] Propagating selected model override to backend: Gemini Helium (High)\n"
        )
        with tempfile.TemporaryDirectory(prefix="agy-smoke-auth-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            # 1) Silent auth failure + timeout stops after 1 attempt and reports auth_required
            calls_fail = {"n": 0}
            base_fail = _make_fake_agy_runner()

            def timeout_auth_runner(cmd, **kwargs):
                if "--print" in cmd:
                    calls_fail["n"] += 1
                    log_path = Path(cmd[cmd.index("--log-file") + 1])
                    log_path.write_text(auth_fail_log, encoding="utf-8")
                    raise subprocess.TimeoutExpired(cmd, 60.0)
                return base_fail(cmd, **kwargs)

            res_fail = aw_mod.run_agy_smoke(
                host_name="asus-nix",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=timeout_auth_runner,
            )
            self.assertEqual(calls_fail["n"], 1)
            self.assertEqual(res_fail["status"], "fail")
            self.assertIn("cli_log_markers", res_fail["failed_checks"])
            self.assertTrue(res_fail["checks"]["cli_log_markers"]["auth_required"])

            # 2) Early "not authenticated, trying silent auth" followed by success is NOT auth_required
            res_ok = aw_mod.run_agy_smoke(
                host_name="asus-nix",
                model="gemini-helium-high",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _b: "/usr/local/bin/agy",
                run_fn=_make_fake_agy_runner(log_text=auth_ok_log),
            )
            self.assertEqual(res_ok["status"], "ok", res_ok)
            self.assertFalse(res_ok["checks"]["cli_log_markers"]["auth_required"])

    def test_resolved_startup_blocked_error_does_not_trigger_post_upgrade_bead(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-resolved-sb-") as td:
            root = Path(td)
            ledger = FactoryLedger(db_path=root / "state.db")
            repo = root / "dotfiles"
            repo.mkdir()

            now_val = [20_000.0]
            current_ver = ["1.6.3"]
            created_calls: list[dict[str, object]] = []

            def fake_smoke(**kwargs):
                ver = current_ver[0]
                return {
                    "ok": True,
                    "status": "ok",
                    "host": kwargs.get("host_name") or "bay-claw",
                    "version": ver,
                    "failed_checks": [],
                    "warn_checks": [],
                    "summary": f"agy {ver}: ok",
                }

            def fake_create(repo_root, title, **kwargs):
                created_calls.append({"title": title, **kwargs})
                return BeadIssue(id=f"dotfiles-sb-{len(created_calls)}", title=title, status="open", priority=kwargs.get("priority", 1))

            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="bay-claw",
                local_version_fn=lambda: current_ver[0],
                local_smoke_fn=fake_smoke,
                list_open_beads_fn=lambda _r: ([], None),
                create_bead_fn=fake_create,
                dolt_push_fn=lambda _r: True,
                now_fn=lambda: now_val[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                dotfiles_repo=str(repo),
                check_upstream=False,
                check_fleet=False,
                startup_error_window_s=3600.0,
                startup_error_unrecovered_threshold=1,
                startup_error_burst_threshold=3,
                startup_error_post_upgrade_burst_threshold=2,
            )

            watcher.tick(cfg_override=cfg, force=True)
            now_val[0] += 400.0
            current_ver[0] = "1.6.4"
            watcher.tick(cfg_override=cfg)

            ledger.record_agy_startup_error(
                error_kind="startup_blocked",
                machine="bay-claw",
                agy_version="1.6.4",
                lane_id="ci-images-ci-16d",
                role="build",
                expected_model="gemini-helium-high",
                recovered=False,
                excerpt="Startup prompt blocked build",
                now=now_val[0] + 10.0,
            )
            resolved_n = ledger.resolve_agy_startup_errors(
                lane_id="ci-images-ci-16d",
                error_kinds=("startup_blocked",),
                resolved_by="startup_blocked_recovered",
                now=now_val[0] + 11.0,
            )
            self.assertEqual(resolved_n, 1)

            now_val[0] += 400.0
            r_resolved = watcher.tick(cfg_override=cfg)
            self.assertEqual(created_calls, [])
            self.assertEqual(r_resolved["startup_error_alerts"], [])

            ledger.record_agy_startup_error(
                error_kind="startup_blocked",
                machine="bay-claw",
                agy_version="1.6.4",
                lane_id="lane-burst-2",
                role="build",
                expected_model="gemini-helium-high",
                recovered=True,
                excerpt="Recovered burst 2",
                now=now_val[0] + 5.0,
            )
            now_val[0] += 400.0
            r_burst = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(len(r_burst["startup_error_alerts"]), 1)

            now_val[0] += 400.0
            watcher.tick(cfg_override=cfg)

            ledger.record_agy_startup_error(
                error_kind="startup_blocked",
                machine="bay-claw",
                agy_version="1.6.4",
                lane_id="lane-unrec",
                role="build",
                expected_model="gemini-helium-high",
                recovered=False,
                excerpt="Genuine unrecovered prompt",
                now=now_val[0] + 5.0,
            )
            now_val[0] += 400.0
            r_unrec = watcher.tick(cfg_override=cfg)
            self.assertEqual(len(created_calls), 2)
            self.assertEqual(r_unrec["beads_created"][0]["unrecovered_count"], 1)

    def test_run_agy_smoke_and_watcher_record_token_usage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-smoke-tokens-") as td:
            root = Path(td)
            ledger = FactoryLedger(db_path=root / "state.db")
            attempts = [0]

            def runner(cmd, **kwargs):
                args = list(cmd)
                if "--version" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="1.6.0\n", stderr="")
                if "--help" in args:
                    return subprocess.CompletedProcess(args, 0, stdout=SAMPLE_AGY_HELP, stderr="")
                if len(args) >= 2 and args[1] == "models":
                    return subprocess.CompletedProcess(args, 0, stdout=SAMPLE_MODELS_STDOUT, stderr="")
                if "--print" in args:
                    attempts[0] += 1
                    if "--log-file" in args:
                        log_path = Path(args[args.index("--log-file") + 1])
                        log_path.write_text(
                            f"I1218 19:00:00.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label=\"Gemini Helium (Low)\"\n"
                            f"I1218 19:00:01.000 1 experiment_manager.go:94] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n",
                            encoding="utf-8",
                        )
                    cwd = Path(kwargs.get("cwd") or ".")
                    hooks_file = cwd / ".agents" / "hooks.json"
                    if hooks_file.is_file():
                        hooks_doc = json.loads(hooks_file.read_text(encoding="utf-8"))
                        hook_cmd = hooks_doc["agy-smoke-hook"]["PreInvocation"][0]["command"]
                        subprocess.run(
                            hook_cmd,
                            shell=True,
                            input=json.dumps({"invocationNum": 0, "conversationId": f"smoke-tok-{attempts[0]}"}),
                            text=True,
                            capture_output=True,
                            check=True,
                        )
                    if attempts[0] == 1:
                        stream = "\n".join(
                            [
                                json.dumps({"event": "init", "conversation_id": "smoke-tok-1", "init": {"model": "gemini-helium-low"}}),
                                json.dumps({"event": "result", "result": {"status": "ERROR", "usage": {"input_tokens": 11, "output_tokens": 3}}}),
                            ]
                        )
                        return subprocess.CompletedProcess(args, 1, stdout=stream + "\n", stderr="tls handshake timeout")
                    stream = "\n".join(
                        [
                            json.dumps({"event": "init", "conversation_id": "smoke-tok-2", "init": {"model": "gemini-helium-low"}}),
                            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "OK"}}),
                            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\n", "usage": {"input_tokens": 20, "cache_read_tokens": 5, "output_tokens": 7, "reasoning_tokens": 2}}}),
                        ]
                    )
                    return subprocess.CompletedProcess(args, 0, stdout=stream + "\n", stderr="")
                raise AssertionError(f"Unexpected cmd: {args}")

            res = aw_mod.run_agy_smoke(
                agy_bin="agy",
                model="gemini-helium-low",
                host_name="bay-claw",
                dotfiles_repo=REPO_ROOT,
                which_fn=lambda _n: "/usr/bin/agy",
                run_fn=runner,
                ledger=ledger,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["checks"]["print_stream_and_hook"]["usage"]["input_tokens"], 20)
            self.assertEqual(res["checks"]["print_stream_and_hook"]["api_calls"], 1)
            rows = ledger.list_token_usage(scope="agy_smoke")
            self.assertEqual(len(rows), 2)
            by_sid = {r.session_id: r for r in rows}
            self.assertEqual(by_sid["smoke-tok-1"].input_tokens, 11)
            self.assertEqual(by_sid["smoke-tok-1"].role, "agy_smoke")
            self.assertEqual(by_sid["smoke-tok-1"].source, "agy_stream_json")
            self.assertEqual(by_sid["smoke-tok-2"].input_tokens, 20)
            self.assertEqual(by_sid["smoke-tok-2"].cache_read_tokens, 5)
            self.assertEqual(by_sid["smoke-tok-2"].output_tokens, 7)
            self.assertEqual(by_sid["smoke-tok-2"].reasoning_tokens, 2)

            ro_ledger = FactoryLedger(db_path=root / "state.db", read_only=True)
            self.assertFalse(
                aw_mod._record_agy_smoke_token_usage(
                    ro_ledger,
                    model="gemini-helium-low",
                    host="bay-claw",
                    parsed_stream={"conversation_id": "ro-1", "usage": {"input_tokens": 5}},
                )
            )
            self.assertFalse(
                aw_mod._record_agy_smoke_token_usage(
                    ledger,
                    model="gemini-helium-low",
                    host="bay-claw",
                    parsed_stream={"conversation_id": "zero-1", "usage": {"input_tokens": 0, "output_tokens": 0}},
                )
            )

            repo = root / "dotfiles"
            repo.mkdir()
            now_val = [1_700_000_000.0]

            def fake_local_smoke_no_ledger(*, model, timeout_s, skip_network, host_name, dotfiles_repo):
                return {
                    "ok": True,
                    "status": "ok",
                    "host": host_name,
                    "version": "1.6.0",
                    "summary": "ok",
                    "checks": {
                        "print_stream_and_hook": {
                            "status": "ok",
                            "model": model,
                            "conversation_id": "fake-local-1",
                            "attempts": 1,
                            "api_calls": 1,
                            "usage": {"input_tokens": 13, "output_tokens": 4},
                        }
                    },
                    "failed_checks": [],
                    "warn_checks": [],
                }

            watcher = aw_mod.AgyWatcher(
                ledger=ledger,
                host_name="bay-claw",
                local_version_fn=lambda: "1.6.0",
                local_smoke_fn=fake_local_smoke_no_ledger,
                remote_hosts_fn=lambda: [("archlinux", "1.6.0")],
                remote_smoke_fn=lambda h: {
                    "ok": True,
                    "status": "ok",
                    "host": h,
                    "version": "1.6.0",
                    "summary": "ok",
                    "checks": {
                        "print": {
                            "status": "ok",
                            "model": "unknown",
                            "conversation_id": "fake-remote-1",
                            "attempts": 1,
                            "api_calls": 1,
                            "usage": {"input_tokens": 9, "output_tokens": 2},
                        }
                    },
                    "failed_checks": [],
                    "warn_checks": [],
                },
                list_open_beads_fn=lambda _r: ([], None),
                now_fn=lambda: now_val[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                dotfiles_repo=str(repo),
                check_upstream=False,
                check_fleet=True,
            )
            watcher.tick(cfg_override=cfg, force=True, dry_run=True)
            self.assertEqual(len(ledger.list_token_usage(scope="agy_smoke")), 2)

            now_val[0] += 400.0
            watcher.tick(cfg_override=cfg, force=True, dry_run=False)
            after_rows = {r.session_id: r for r in ledger.list_token_usage(scope="agy_smoke")}
            self.assertIn("fake-local-1", after_rows)
            self.assertIn("fake-remote-1", after_rows)
            self.assertEqual(after_rows["fake-local-1"].input_tokens, 13)
            self.assertEqual(after_rows["fake-remote-1"].input_tokens, 9)
            self.assertEqual(after_rows["fake-remote-1"].model, cfg.smoke_model)

    def test_run_agy_smoke_retries_models_once_after_print_silent_auth(self) -> None:
        sign_in_err = (
            "Fetching available models...\n"
            "Error: Please sign in to view available models. Launch the CLI without arguments to sign in."
        )
        ok_log_base = (
            f"I1228 13:23:42.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label=\"Gemini Helium (High)\"\n"
            f"I1228 13:23:42.001 1 experiment_manager.go:94] {AGY_EXPERIMENTS_REFRESHED_MARKER}\n"
        )
        silent_auth_ok_log = (
            "I1228 13:23:42.000 1 auth.go:88] Print mode: not authenticated, trying silent auth\n"
            "I1228 13:23:42.500 1 auth.go:95] Print mode: silent auth succeeded\n"
            + ok_log_base
        )
        silent_auth_fail_log = (
            "I1228 13:23:42.000 1 auth.go:88] Print mode: not authenticated, trying silent auth\n"
            "E1228 13:23:42.500 1 auth.go:99] Print mode: silent auth failed\n"
        )

        with tempfile.TemporaryDirectory(prefix="agy-smoke-auth-retry-") as td, mock.patch.dict(
            os.environ,
            {
                "FACTORY_PROACTIVE_CONFIG": str(Path(td) / "proactive.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(Path(td) / "thinker-watch.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(Path(td) / "experiments.json"),
            },
        ):
            def run_scenario(
                models_outcomes: list[object],
                print_outcomes: list[tuple[int, str, str, str | None]] | None = None,
            ):
                call_order: list[str] = []
                models_calls = [0]
                print_calls = [0]
                base_runner = _make_fake_agy_runner(log_text=silent_auth_ok_log)

                def runner(cmd, **kwargs):
                    args = list(cmd)
                    if "--version" in args:
                        call_order.append("--version")
                        return base_runner(cmd, **kwargs)
                    if "--help" in args:
                        call_order.append("--help")
                        return base_runner(cmd, **kwargs)
                    if len(args) >= 2 and args[1] == "models":
                        call_order.append("models")
                        idx = models_calls[0]
                        models_calls[0] += 1
                        outcome = models_outcomes[idx]
                        if isinstance(outcome, BaseException):
                            raise outcome
                        return outcome
                    if "--print" in args:
                        call_order.append("--print")
                        if print_outcomes is None:
                            return base_runner(cmd, **kwargs)
                        idx = print_calls[0]
                        print_calls[0] += 1
                        rc, stdout, stderr, log_text = print_outcomes[idx]
                        if "--log-file" in args and log_text is not None:
                            Path(args[args.index("--log-file") + 1]).write_text(log_text, encoding="utf-8")
                        cwd = Path(kwargs.get("cwd") or ".")
                        hooks_file = cwd / ".agents" / "hooks.json"
                        if hooks_file.is_file():
                            hooks_doc = json.loads(hooks_file.read_text(encoding="utf-8"))
                            hook_cmd = hooks_doc["agy-smoke-hook"]["PreInvocation"][0]["command"]
                            subprocess.run(
                                hook_cmd,
                                shell=True,
                                input=json.dumps({"invocationNum": 0, "conversationId": "smoke-conv-1"}),
                                text=True,
                                capture_output=True,
                                check=True,
                            )
                        return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr=stderr)
                    raise AssertionError(f"Unexpected agy invocation: {args}")

                res = aw_mod.run_agy_smoke(
                    host_name="asus-nix",
                    dotfiles_repo=REPO_ROOT,
                    which_fn=lambda _b: "/usr/local/bin/agy",
                    run_fn=runner,
                )
                return res, call_order, models_calls[0]

            ok_stream = "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "smoke-conv-1", "init": {"model": "gemini-helium-high"}}),
                    json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "OK"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK\n"}}),
                ]
            ) + "\n"

            res1, order1, mcalls1 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(order1, ["--version", "--help", "models", "--print", "models"])
            self.assertEqual(mcalls1, 2)
            self.assertEqual(res1["status"], "ok", res1)
            self.assertEqual(res1["checks"]["models"]["status"], "ok")
            self.assertEqual(res1["checks"]["models"]["attempts"], 2)
            self.assertIs(res1["checks"]["models"]["retried_after_print_auth"], True)
            self.assertIs(res1["checks"]["cli_log_markers"]["silent_auth_succeeded"], True)

            res2, order2, mcalls2 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(order2, ["--version", "--help", "models", "--print", "models"])
            self.assertEqual(mcalls2, 2)
            self.assertEqual(res2["status"], "warn")
            self.assertEqual(res2["checks"]["models"]["status"], "warn")
            self.assertEqual(res2["checks"]["models"]["attempts"], 2)
            self.assertIs(res2["checks"]["models"]["retried_after_print_auth"], True)

            res3, _order3, mcalls3 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ],
                print_outcomes=[(1, "", "auth required", silent_auth_fail_log)],
            )
            self.assertEqual(mcalls3, 1)
            self.assertEqual(res3["status"], "fail")
            self.assertIs(res3["checks"]["cli_log_markers"]["auth_required"], True)
            self.assertIs(res3["checks"]["cli_log_markers"]["silent_auth_succeeded"], False)

            res4, _order4, mcalls4 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout="gemini-4-hydrogen-low  Low\n", stderr=""),
                ]
            )
            self.assertEqual(mcalls4, 2)
            self.assertEqual(res4["status"], "fail")
            self.assertEqual(res4["checks"]["models"]["status"], "fail")
            self.assertTrue(res4["checks"]["models"]["missing_models"])
            self.assertIs(res4["checks"]["models"]["retried_after_print_auth"], True)

            res5, _order5, mcalls5 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ],
                print_outcomes=[(0, ok_stream, "", ok_log_base)],
            )
            self.assertEqual(mcalls5, 1)
            self.assertEqual(res5["checks"]["models"]["status"], "warn")
            self.assertIs(res5["checks"]["cli_log_markers"]["silent_auth_succeeded"], False)
            self.assertNotIn("retried_after_print_auth", res5["checks"]["models"])

            res6a, order6a, mcalls6a = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr="Error: timed out waiting for models"),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(mcalls6a, 2)
            self.assertEqual(order6a, ["--version", "--help", "models", "models", "--print"])
            self.assertEqual(res6a["status"], "ok")
            self.assertNotIn("retried_after_print_auth", res6a["checks"]["models"])

            res6b, order6b, mcalls6b = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout="gemini-4-hydrogen-low  Low\n", stderr=""),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ]
            )
            self.assertEqual(mcalls6b, 1)
            self.assertEqual(order6b, ["--version", "--help", "models", "--print"])
            self.assertEqual(res6b["status"], "fail")
            self.assertEqual(res6b["checks"]["models"]["status"], "fail")
            self.assertNotIn("retried_after_print_auth", res6b["checks"]["models"])

            res7, order7, mcalls7 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.CompletedProcess(["agy", "models"], 0, stdout=SAMPLE_MODELS_STDOUT, stderr=""),
                ],
                print_outcomes=[
                    (1, "", "Error: TLS handshake timeout", silent_auth_ok_log),
                    (0, ok_stream, "", ok_log_base),
                ],
            )
            self.assertEqual(order7, ["--version", "--help", "models", "--print", "--print", "models"])
            self.assertEqual(mcalls7, 2)
            self.assertEqual(res7["status"], "ok")
            self.assertEqual(res7["checks"]["models"]["status"], "ok")
            self.assertEqual(res7["checks"]["models"]["attempts"], 2)
            self.assertIs(res7["checks"]["models"]["retried_after_print_auth"], True)

            res8, order8, mcalls8 = run_scenario(
                [
                    subprocess.CompletedProcess(["agy", "models"], 1, stdout="", stderr=sign_in_err),
                    subprocess.TimeoutExpired(["agy", "models"], 45.0),
                ]
            )
            self.assertEqual(order8, ["--version", "--help", "models", "--print", "models"])
            self.assertEqual(mcalls8, 2)
            self.assertEqual(res8["status"], "warn")
            self.assertEqual(res8["checks"]["models"]["status"], "warn")
            self.assertEqual(res8["checks"]["models"]["attempts"], 2)
            self.assertIs(res8["checks"]["models"]["retried_after_print_auth"], True)

    def test_agy_upstream_release_resolution_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy-watch-upstream-resolve-") as td:
            root = Path(td)
            dotfiles_dir = root / "dotfiles"
            dotfiles_dir.mkdir()
            ledger = FactoryLedger(db_path=root / "state.db")

            clock = [5000.0]
            local_ver = ["1.8.0"]
            open_beads: list[BeadIssue] = [
                BeadIssue(id="dotfiles-up-1", title="[agy-watch] Prepare dotfiles for upstream agy 1.8.0", status="open", repo="dotfiles")
            ]
            beads_err: list[str | None] = [None]
            closed_calls: list[str] = []

            def fake_close(_repo_root, issue_id, **kwargs):
                closed_calls.append(issue_id)
                return {"closed": True, "id": issue_id}

            watcher = aw_mod.AgyWatcher(
                ledger,
                host_name="archlinux",
                local_version_fn=lambda: local_ver[0],
                local_smoke_fn=lambda **kw: {"ok": True, "status": "ok", "host": "archlinux", "version": local_ver[0], "summary": "ok", "failed_checks": [], "warn_checks": []},
                remote_hosts_fn=lambda: [],
                upstream_release_fn=lambda _url: {"version": "1.8.0", "date": "2026-12-31", "url": "/docs/changelog/#1.8.0", "highlights": []},
                list_open_beads_fn=lambda _repo: (list(open_beads), beads_err[0]),
                create_bead_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected bead creation")),
                close_bead_fn=fake_close,
                dolt_push_fn=lambda _repo: True,
                now_fn=lambda: clock[0],
            )
            cfg = aw_mod.AgyWatchConfig(
                enabled=True,
                mode="auto_fix",
                check_fleet=False,
                dotfiles_repo=str(dotfiles_dir),
                local_poll_interval_s=60.0,
                upstream_poll_interval_s=300.0,
                smoke_max_age_s=3600.0,
            )

            ledger.upsert_agy_watch_item(
                "agy-upstream:1.8.0",
                source_type="agy_upstream_release",
                host="archlinux",
                version="1.8.0",
                status="open",
                bead_id="dotfiles-up-1",
                repo_root=str(dotfiles_dir),
                now=clock[0] - 100.0,
            )
            ledger.upsert_agy_watch_item(
                "agy-upstream:1.7.5",
                source_type="agy_upstream_release",
                host="archlinux",
                version="1.7.5",
                status="open",
                bead_id="",
                repo_root=str(dotfiles_dir),
                now=clock[0] - 100.0,
            )

            watcher.tick(cfg_override=cfg, force=True, dry_run=True)
            self.assertEqual(ledger.get_agy_watch_item("agy-upstream:1.8.0").status, "open")
            self.assertEqual(ledger.get_agy_watch_item("agy-upstream:1.7.5").status, "open")
            self.assertEqual(closed_calls, [])

            clock[0] += 400.0
            watcher.tick(cfg_override=cfg)
            self.assertEqual(ledger.get_agy_watch_item("agy-upstream:1.8.0").status, "open")
            item_no_bead = ledger.get_agy_watch_item("agy-upstream:1.7.5")
            self.assertEqual(item_no_bead.status, "resolved")
            self.assertEqual(item_no_bead.meta.get("resolved_version"), "1.8.0")
            self.assertEqual(item_no_bead.meta.get("resolved_by"), "local_upgraded")
            self.assertEqual(closed_calls, [])

            open_beads.clear()
            beads_err[0] = "dolt timeout"
            clock[0] += 400.0
            watcher.tick(cfg_override=cfg)
            self.assertEqual(ledger.get_agy_watch_item("agy-upstream:1.8.0").status, "open")
            self.assertEqual(closed_calls, [])

            beads_err[0] = None
            clock[0] += 400.0
            watcher.tick(cfg_override=cfg)
            resolved_up = ledger.get_agy_watch_item("agy-upstream:1.8.0")
            self.assertEqual(resolved_up.status, "resolved")
            self.assertEqual(resolved_up.meta.get("resolved_version"), "1.8.0")
            self.assertEqual(resolved_up.meta.get("resolved_by"), "local_upgraded")
            self.assertEqual(closed_calls, [])

    def test_parse_agy_stream_json_step_update_without_duration_seconds(self) -> None:
        from lib import telemetry as tel_mod

        lines = [
            json.dumps({"event": "init", "conversation_id": "conv-167", "init": {"model": "gemini-helium-high"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "ready",
                        "usage": {
                            "input_tokens": 120,
                            "output_tokens": 30,
                            "cache_read_tokens": 40,
                            "reasoning_tokens": 10,
                        },
                    },
                }
            ),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ready"}}),
        ]
        parsed = tel_mod.parse_agy_stream_json(lines, {})
        self.assertEqual(parsed["api_calls"], 1)
        self.assertEqual(
            parsed["usage"],
            {
                "input_tokens": 120,
                "cache_read_tokens": 40,
                "cache_write_tokens": 0,
                "output_tokens": 30,
                "reasoning_tokens": 10,
            },
        )
        self.assertIsNone(parsed["elapsed_ms"])
        self.assertEqual(parsed["assistant_text"], "ready")


if __name__ == "__main__":
    unittest.main()
