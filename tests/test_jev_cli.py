from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.controller import FactoryController
from lib.herdr_client import HerdrClient
from lib.jev_eval import GATE_DISPATCH
from lib.jev_questions import FactoryJevRouter
from lib.jev_watch import JevWatchConfig, JevWatcher
from lib.ledger import FactoryLedger


def _load_factory_ctl_module():
    name = "factory_ctl_jev_cli_test"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(FACTORY_CTL))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _isolated_env(root: Path) -> dict[str, str]:
    drop_keys = {
        "TYPESAFE_API_KEY",
        "FACTORY_JEV_MODEL",
        "FACTORY_JEV_CANDIDATE_MODEL",
        "FACTORY_JEV_SHADOW_ON_ACTIVE",
        "FACTORY_JEV_WATCH_PAUSED",
        "FACTORY_JEV_CONFIG",
        "FACTORY_JEV_WATCH_CONFIG",
        "FACTORY_STATE_DIR",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop_keys}
    xdg_cfg = root / "xdg-config"
    xdg_state = root / "xdg-state"
    fake_home = root / "home"
    xdg_cfg.mkdir(parents=True, exist_ok=True)
    xdg_state.mkdir(parents=True, exist_ok=True)
    fake_home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(fake_home)
    env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env["XDG_STATE_HOME"] = str(xdg_state)
    env["FACTORY_JEV_CONFIG"] = str(root / "jev.json")
    env["FACTORY_JEV_WATCH_CONFIG"] = str(root / "jev-watch.json")
    env["FACTORY_STATE_DIR"] = str(root / "state")
    return env


def _run_ctl(args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(FACTORY_CTL), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class JevCliTests(unittest.TestCase):
    def test_jev_config_read_update_clear_shadow_and_reject_latest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-cli-cfg-") as td:
            root = Path(td)
            env = _isolated_env(root)
            cfg_path = root / "custom-jev.json"

            p_read = _run_ctl(["jev", "config", "--config-path", str(cfg_path), "--json"], env=env)
            self.assertEqual(p_read.returncode, 0, p_read.stderr)
            doc_read = json.loads(p_read.stdout)
            self.assertEqual(doc_read["config_path"], str(cfg_path))
            self.assertEqual(doc_read["model"], "")
            self.assertEqual(doc_read["effective_model"], doc_read["default_model"])
            self.assertEqual(doc_read["candidate_model"], "")
            self.assertFalse(doc_read["shadow_candidate_on_active"])

            p_upd = _run_ctl(
                [
                    "jev",
                    "config",
                    "--config-path",
                    str(cfg_path),
                    "--model",
                    "jev-1.15.0",
                    "--candidate-model",
                    "jev-1.16.0",
                    "--shadow-on-active",
                    "true",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(p_upd.returncode, 0, p_upd.stderr)
            doc_upd = json.loads(p_upd.stdout)
            self.assertEqual(doc_upd["saved"], str(cfg_path))
            self.assertEqual(doc_upd["model"], "jev-1.15.0")
            self.assertEqual(doc_upd["effective_model"], "jev-1.15.0")
            self.assertEqual(doc_upd["candidate_model"], "jev-1.16.0")
            self.assertTrue(doc_upd["shadow_candidate_on_active"])
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["candidate_model"], "jev-1.16.0")

            p_clear_word = _run_ctl(
                ["jev", "config", "--config-path", str(cfg_path), "--candidate-model", "clear", "--json"],
                env=env,
            )
            self.assertEqual(p_clear_word.returncode, 0, p_clear_word.stderr)
            self.assertEqual(json.loads(p_clear_word.stdout)["candidate_model"], "")

            p_set_again = _run_ctl(
                [
                    "jev",
                    "config",
                    "--config-path",
                    str(cfg_path),
                    "--candidate-model",
                    "jev-1.17.0",
                    "--shadow-on-active",
                    "false",
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(p_set_again.returncode, 0, p_set_again.stderr)
            doc_again = json.loads(p_set_again.stdout)
            self.assertEqual(doc_again["candidate_model"], "jev-1.17.0")
            self.assertFalse(doc_again["shadow_candidate_on_active"])

            p_clear_empty = _run_ctl(
                ["jev", "config", "--config-path", str(cfg_path), "--candidate-model", "", "--json"],
                env=env,
            )
            self.assertEqual(p_clear_empty.returncode, 0, p_clear_empty.stderr)
            self.assertEqual(json.loads(p_clear_empty.stdout)["candidate_model"], "")

            p_bad_model = _run_ctl(
                ["jev", "config", "--config-path", str(cfg_path), "--model", "jev-latest"],
                env=env,
            )
            self.assertNotEqual(p_bad_model.returncode, 0)
            self.assertIn("latest", p_bad_model.stderr.lower())
            self.assertNotIn("Traceback", p_bad_model.stderr)

            p_bad_cand = _run_ctl(
                ["jev", "config", "--config-path", str(cfg_path), "--candidate-model", "jev-latest"],
                env=env,
            )
            self.assertNotEqual(p_bad_cand.returncode, 0)
            self.assertIn("latest", p_bad_cand.stderr.lower())
            self.assertNotIn("Traceback", p_bad_cand.stderr)

    def test_jev_smoke_and_eval_default_offline_and_reject_latest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-cli-eval-") as td:
            root = Path(td)
            env = _isolated_env(root)

            p_smoke_json = _run_ctl(["jev", "smoke", "--json"], env=env)
            self.assertEqual(p_smoke_json.returncode, 0, p_smoke_json.stderr)
            smoke_doc = json.loads(p_smoke_json.stdout)
            self.assertEqual(smoke_doc["mode"], "offline")
            self.assertEqual(smoke_doc["status"], "ok")
            self.assertEqual(smoke_doc["missing_gates"], [])
            self.assertEqual(set(smoke_doc["gates_covered"]), set(GATE_DISPATCH.keys()))
            self.assertEqual(len(smoke_doc["gates_covered"]), 15)
            self.assertFalse(smoke_doc["model_check"]["checked"])

            p_smoke_txt = _run_ctl(["jev", "smoke"], env=env)
            self.assertEqual(p_smoke_txt.returncode, 0, p_smoke_txt.stderr)
            self.assertIn("[offline]", p_smoke_txt.stdout)
            self.assertIn("status=OK", p_smoke_txt.stdout)

            p_eval_json = _run_ctl(["jev", "eval", "--candidate", "jev-1.16.0", "--json"], env=env)
            self.assertEqual(p_eval_json.returncode, 0, p_eval_json.stderr)
            eval_doc = json.loads(p_eval_json.stdout)
            self.assertEqual(eval_doc["mode"], "offline")
            self.assertEqual(eval_doc["status"], "ok")
            self.assertEqual(eval_doc["candidate_model"], "jev-1.16.0")
            self.assertEqual(eval_doc["estimate"]["models_count"], 2)
            self.assertGreater(eval_doc["estimate"]["estimated_input_tokens"], 0)
            self.assertGreater(eval_doc["estimate"]["estimated_cost_usd"], 0.0)
            self.assertFalse(eval_doc["model_check"]["checked"])

            p_eval_txt = _run_ctl(
                ["jev", "eval", "--baseline", "jev-1.14.0", "--candidate", "jev-1.16.0", "--gates", "intake,watchdog"],
                env=env,
            )
            self.assertEqual(p_eval_txt.returncode, 0, p_eval_txt.stderr)
            self.assertIn("jev-1.14.0 vs jev-1.16.0", p_eval_txt.stdout)
            self.assertIn("estimate:", p_eval_txt.stdout)
            self.assertIn("models=2", p_eval_txt.stdout)

            p_eval_latest = _run_ctl(["jev", "eval", "--candidate", "jev-latest"], env=env)
            self.assertNotEqual(p_eval_latest.returncode, 0)
            self.assertIn("latest", p_eval_latest.stderr.lower())
            self.assertNotIn("Traceback", p_eval_latest.stderr)

            p_models_nokey = _run_ctl(["jev", "models", "--json"], env=env)
            self.assertNotEqual(p_models_nokey.returncode, 0)
            self.assertIn("TYPESAFE_API_KEY", p_models_nokey.stderr)
            self.assertNotIn("Traceback", p_models_nokey.stderr)

    def test_jev_models_mocked_via_module(self) -> None:
        mod = _load_factory_ctl_module()
        live_alias_catalog = {
            "raw_count": 2,
            "models": ["jev-latest", "jev-preview"],
            "pinned_ids": [],
            "aliases": {"jev-latest": "", "jev-preview": ""},
            "deprecated_ids": [],
            "lts_ids": [],
            "metadata_by_id": {
                "jev-latest": {
                    "id": "jev-latest",
                    "release_date": "2026-10-22T02:00:00+00:00",
                    "description": "The latest iteration of TypeSafe's System One Model: Jev",
                },
                "jev-preview": {
                    "id": "jev-preview",
                    "release_date": "2026-10-14T20:14:00+00:00",
                    "description": "Preview the next version of Jev",
                },
            },
        }
        fake_docs = {
            "pinned_ids": ["jev-1.13.0", "jev-1.14.0", "jev-1.16.0"],
            "lts_ids": ["jev-1.16.0"],
            "deprecated_ids": [],
            "source": "docs",
        }

        buf = io.StringIO()
        with mock.patch.object(mod, "get_configured_pinned_model", return_value="jev-1.13.0"), mock.patch.object(
            mod, "fetch_typesafe_models", return_value=live_alias_catalog
        ), mock.patch.object(
            mod, "fetch_typesafe_docs_models", return_value=fake_docs
        ), redirect_stdout(buf):
            rc = mod.main(["jev", "models", "--models-url", "https://example.invalid/v1/models", "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["models_url"], "https://example.invalid/v1/models")
        self.assertEqual(doc["docs_error"], "")
        self.assertTrue(doc["catalog"]["docs_checked"])
        self.assertTrue(doc["catalog"]["alias_only"])
        self.assertEqual(doc["catalog"]["lts_ids"], ["jev-1.16.0"])
        self.assertEqual(doc["analysis"]["status"], "warn")
        self.assertTrue(doc["analysis"]["pinned_present"])
        self.assertEqual(doc["analysis"]["latest_available_pin"], "jev-1.16.0")
        self.assertEqual(doc["analysis"]["latest_lts_pin"], "jev-1.16.0")

        buf_txt = io.StringIO()
        with mock.patch.object(mod, "get_configured_pinned_model", return_value="jev-1.16.0"), mock.patch.object(
            mod, "fetch_typesafe_models", return_value=live_alias_catalog
        ), mock.patch.object(
            mod, "fetch_typesafe_docs_models", return_value=fake_docs
        ), redirect_stdout(buf_txt):
            rc_txt = mod.main(["jev", "models", "--models-url", "https://example.invalid/v1/models"])
        self.assertEqual(rc_txt, 0)
        out_txt = buf_txt.getvalue()
        self.assertIn("[OK]", out_txt)
        self.assertIn("alias_only=true", out_txt)
        self.assertIn("docs_checked=true", out_txt)
        self.assertIn("lts=jev-1.16.0", out_txt)
        self.assertIn("lts_ids: jev-1.16.0", out_txt)
        self.assertIn("2026-10-22T02:00:00+00:00", out_txt)

        buf_nodocs = io.StringIO()
        with mock.patch.object(mod, "get_configured_pinned_model", return_value="jev-1.13.0"), mock.patch.object(
            mod, "fetch_typesafe_models", return_value=live_alias_catalog
        ), mock.patch.object(
            mod, "fetch_typesafe_docs_models", side_effect=AssertionError("must skip docs")
        ), redirect_stdout(buf_nodocs):
            rc_nodocs = mod.main(["jev", "models", "--no-docs", "--json"])
        self.assertEqual(rc_nodocs, 0)
        doc_nodocs = json.loads(buf_nodocs.getvalue())
        self.assertEqual(doc_nodocs["docs_url"], "")
        self.assertFalse(doc_nodocs["catalog"]["docs_checked"])
        self.assertTrue(doc_nodocs["analysis"]["alias_only"])
        self.assertIsNone(doc_nodocs["analysis"]["pinned_present"])
        self.assertEqual(doc_nodocs["analysis"]["status"], "ok")

        buf_docserr = io.StringIO()
        with mock.patch.object(mod, "get_configured_pinned_model", return_value="jev-1.13.0"), mock.patch.object(
            mod, "fetch_typesafe_models", return_value=live_alias_catalog
        ), mock.patch.object(
            mod, "fetch_typesafe_docs_models", side_effect=RuntimeError("docs timeout")
        ), redirect_stdout(buf_docserr):
            rc_err = mod.main(["jev", "models", "--docs-url", "https://example.invalid/models.md", "--json"])
        self.assertEqual(rc_err, 0)
        doc_err = json.loads(buf_docserr.getvalue())
        self.assertEqual(doc_err["docs_error"], "docs timeout")
        self.assertEqual(doc_err["analysis"]["docs_error"], "docs timeout")
        self.assertEqual(doc_err["analysis"]["status"], "ok")
        self.assertIsNone(doc_err["analysis"]["pinned_present"])

    def test_jev_watch_cli_lifecycle_and_tick(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-cli-") as td:
            root = Path(td)
            env = _isolated_env(root)
            cfg_path = root / "jev-watch.json"
            db_path = root / "state.db"
            repo_dir = root / "dotfiles"
            repo_dir.mkdir()

            p_init = _run_ctl(
                [
                    "--db",
                    str(db_path),
                    "jev-watch",
                    "init",
                    "--enable",
                    "--dotfiles-repo",
                    str(repo_dir),
                    "--models-url",
                    "https://example.invalid/v1/models",
                    "--docs-url",
                    "https://example.invalid/models.md",
                    "--no-docs",
                    "--poll-interval",
                    "3600",
                    "--timeout",
                    "20",
                    "--no-auto-close",
                    "--no-dolt-sync",
                    "--config-path",
                    str(cfg_path),
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(p_init.returncode, 0, p_init.stderr)
            init_doc = json.loads(p_init.stdout)
            self.assertEqual(init_doc["saved"], str(cfg_path))
            self.assertTrue(init_doc["config"]["enabled"])
            self.assertEqual(init_doc["config"]["mode"], "propose")
            self.assertEqual(init_doc["config"]["dotfiles_repo"], str(repo_dir))
            self.assertEqual(init_doc["config"]["models_url"], "https://example.invalid/v1/models")
            self.assertEqual(init_doc["config"]["docs_url"], "https://example.invalid/models.md")
            self.assertFalse(init_doc["config"]["check_docs"])
            self.assertEqual(init_doc["config"]["poll_interval_s"], 3600.0)
            self.assertEqual(init_doc["config"]["timeout_s"], 20.0)
            self.assertFalse(init_doc["config"]["auto_close_resolved"])
            self.assertFalse(init_doc["config"]["sync_dolt"])

            p_pause = _run_ctl(
                ["--db", str(db_path), "jev-watch", "pause", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertEqual(p_pause.returncode, 0, p_pause.stderr)
            self.assertTrue(json.loads(p_pause.stdout)["paused"])

            p_status = _run_ctl(
                ["--db", str(db_path), "jev-watch", "status", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertEqual(p_status.returncode, 0, p_status.stderr)
            st_doc = json.loads(p_status.stdout)
            self.assertTrue(st_doc["config"]["paused"])
            self.assertTrue(st_doc["effective_paused"])
            self.assertEqual(st_doc["items"], [])

            p_resume = _run_ctl(
                ["--db", str(db_path), "jev-watch", "resume", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertEqual(p_resume.returncode, 0, p_resume.stderr)
            self.assertFalse(json.loads(p_resume.stdout)["paused"])

            p_disable = _run_ctl(
                [
                    "--db",
                    str(db_path),
                    "jev-watch",
                    "init",
                    "--disable",
                    "--config-path",
                    str(cfg_path),
                    "--json",
                ],
                env=env,
            )
            self.assertEqual(p_disable.returncode, 0, p_disable.stderr)
            self.assertFalse(json.loads(p_disable.stdout)["config"]["enabled"])

            p_skip = _run_ctl(
                ["--db", str(db_path), "jev-watch", "tick", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertEqual(p_skip.returncode, 0, p_skip.stderr)
            skip_doc = json.loads(p_skip.stdout)
            self.assertTrue(skip_doc["ok"])
            self.assertTrue(skip_doc["skipped"])
            self.assertEqual(skip_doc["reason"], "disabled")

            p_force = _run_ctl(
                ["--db", str(db_path), "jev-watch", "tick", "--force", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertNotEqual(p_force.returncode, 0)
            force_doc = json.loads(p_force.stdout)
            self.assertFalse(force_doc["ok"])
            self.assertEqual(force_doc["reason"], "fetch_error")
            self.assertIn("TYPESAFE_API_KEY", force_doc["error"])
            self.assertNotIn("Traceback", p_force.stderr)

            mod = _load_factory_ctl_module()
            buf = io.StringIO()
            fake_tick = {
                "ok": True,
                "skipped": False,
                "reason": "",
                "pinned_model": "jev-1.13.0",
                "analysis": {"status": "ok"},
                "created_beads": [],
                "resolved_items": [],
                "error": "",
            }
            with mock.patch.object(FactoryController, "tick_jev_watch", return_value=fake_tick) as mock_tick, redirect_stdout(buf):
                rc = mod.main(
                    ["--db", str(db_path), "jev-watch", "tick", "--force", "--config-path", str(cfg_path), "--json"]
                )
            self.assertEqual(rc, 0)
            mock_tick.assert_called_once_with(force=True)
            self.assertEqual(json.loads(buf.getvalue())["pinned_model"], "jev-1.13.0")

            ledger = FactoryLedger(db_path=db_path)
            ledger.upsert_jev_watch_item(
                fingerprint="jev-upgrade:jev-1.14.0",
                source_type="upstream_release",
                model_id="jev-1.14.0",
                status="open",
                bead_id="dotfiles-42",
                repo_root=str(repo_dir),
                title="[jev-watch] Newer pin",
                summary="upgrade",
            )
            p_status2 = _run_ctl(
                ["--db", str(db_path), "jev-watch", "status", "--config-path", str(cfg_path), "--json"],
                env=env,
            )
            self.assertEqual(p_status2.returncode, 0, p_status2.stderr)
            items = json.loads(p_status2.stdout)["items"]
            self.assertTrue(any(item["fingerprint"] == "jev-upgrade:jev-1.14.0" for item in items))


class ControllerJevWatchTests(unittest.TestCase):
    def _make_ctl(
        self,
        root: Path,
        *,
        cfg: JevWatchConfig | None = None,
        watcher: JevWatcher | None = None,
    ) -> FactoryController:
        ledger = FactoryLedger(db_path=root / "state.db")
        return FactoryController(
            ledger=ledger,
            herdr=HerdrClient(dry_run=True),
            jev=FactoryJevRouter(calibration_log=root / "jev-cal.jsonl", active_gates={}),
            dry_run=True,
            jev_watch_config=cfg,
            jev_watcher=watcher,
        )

    def test_tick_jev_watch_and_async_kick(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-ctl-test-") as td:
            root = Path(td)
            repo_dir = root / "dotfiles"
            repo_dir.mkdir()
            calls: list[bool] = []
            done = threading.Event()
            created_labels: list[tuple[str, ...]] = []

            def fake_create(_repo, title, **kwargs):
                created_labels.append(tuple(kwargs.get("labels") or ()))
                return {"id": "dotfiles-77", "title": title}

            def fake_fetch(*, models_url, timeout_s):
                return {
                    "raw_count": 2,
                    "models": ["jev-1.13.0", "jev-1.14.0"],
                    "pinned_ids": ["jev-1.13.0", "jev-1.14.0"],
                    "aliases": {},
                    "deprecated_ids": [],
                    "lts_ids": [],
                    "metadata_by_id": {},
                }

            ledger = FactoryLedger(db_path=root / "state.db")
            cfg_disabled = JevWatchConfig(enabled=False, dotfiles_repo=str(repo_dir))
            watcher = JevWatcher(
                ledger,
                config=cfg_disabled,
                pinned_model_fn=lambda: "jev-1.13.0",
                models_fetch_fn=fake_fetch,
                bead_create_fn=fake_create,
                dolt_push_fn=lambda _p: True,
            )
            orig_tick = watcher.tick

            def spy_tick(*, force: bool = False):
                calls.append(force)
                try:
                    return orig_tick(force=force)
                finally:
                    done.set()

            watcher.tick = spy_tick  # type: ignore[method-assign]

            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(calibration_log=root / "jev-cal.jsonl", active_gates={}),
                dry_run=True,
                jev_watch_config=cfg_disabled,
                jev_watcher=watcher,
            )
            self.assertFalse(ctl._maybe_kick_jev_watch_async())
            self.assertEqual(calls, [])

            ctl._explicit_jev_watch_config = JevWatchConfig(enabled=True, paused=True, dotfiles_repo=str(repo_dir))
            self.assertFalse(ctl._maybe_kick_jev_watch_async())
            self.assertEqual(calls, [])

            ctl._explicit_jev_watch_config = JevWatchConfig(enabled=True, paused=False, dotfiles_repo=str(repo_dir))
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "1"}):
                self.assertFalse(ctl._maybe_kick_jev_watch_async())
            self.assertEqual(calls, [])

            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "0"}):
                self.assertTrue(ctl._maybe_kick_jev_watch_async())
                self.assertIsNotNone(ctl._jev_watch_thread)
                self.assertEqual(ctl._jev_watch_thread.name, "factory-jev-watch")
                self.assertTrue(done.wait(timeout=5.0))
                ctl._jev_watch_thread.join(timeout=5.0)
            self.assertEqual(calls, [False])
            self.assertEqual(len(created_labels), 1)
            self.assertNotIn("auto-factory", created_labels[0])
            self.assertIn("jev-watch", created_labels[0])

            # Cooldown prevents immediate second async kick
            self.assertFalse(ctl._maybe_kick_jev_watch_async())
            self.assertEqual(calls, [False])

            # Direct forced tick still executes
            forced_res = ctl.tick_jev_watch(force=True)
            self.assertTrue(forced_res["ok"])
            self.assertEqual(calls, [False, True])

    def test_default_controller_wires_dynamic_jev_watcher(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-ctl-default-") as td:
            ctl = self._make_ctl(Path(td))
            self.assertIsInstance(ctl.jev_watcher, JevWatcher)
            self.assertIsNone(ctl._explicit_jev_watch_config)
            self.assertIsNone(ctl.jev_watcher._config)
            self.assertIsNone(ctl._jev_watch_thread)


if __name__ == "__main__":
    unittest.main()
