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
        f"I1218 19:00:00.000 1 model_config_manager.go:410] {AGY_MODEL_PROPAGATED_MARKER} label=\"Gemini 4 Hydrogen (Low)\"\n"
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


if __name__ == "__main__":
    unittest.main()
