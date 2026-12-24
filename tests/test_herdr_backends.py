"""Deterministic unit tests for dual-backend Herdr support (TUI + herdr-app/hc)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL_PATH = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
PERMISSIONS_JSON = FACTORY_CFG / "permissions.json"

if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib import herdr_backends  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.herdr_backends import (  # noqa: E402
    HerdrAppBackend,
    HerdrBackend,
    HerdrError,
    HerdrTuiBackend,
    detect_herdr_backend,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402


def _load_factory_ctl_module() -> Any:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_under_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _sample_spaces() -> list[dict[str, Any]]:
    return [
        {
            "id": "sp1",
            "name": "factory-hq",
            "active": True,
            "folder": "/tmp/hq",
            "tabs": [
                {
                    "id": "tab1",
                    "active": True,
                    "terminals": [
                        {
                            "pane": "p1",
                            "terminal": "t1",
                            "name": "ceo",
                            "app": "pi",
                            "status": "idle",
                        },
                        {
                            "pane": "p2",
                            "terminal": "t2",
                            "name": "watch",
                            "app": "bash",
                            "status": "running",
                        },
                    ],
                },
                {
                    "id": "tab2",
                    "active": False,
                    "terminals": [
                        {
                            "pane": "p3",
                            "terminal": "t3",
                            "name": "",
                            "app": "codex",
                            "status": "working",
                        }
                    ],
                },
            ],
        },
        {
            "id": "sp2",
            "name": "lane-1",
            "active": False,
            "folder": "/tmp/wt-lane-1",
            "tabs": [
                {
                    "id": "tab3",
                    "active": False,
                    "terminals": [
                        {
                            "pane": "p4",
                            "terminal": "t4",
                            "name": "build-1",
                            "app": "claude",
                            "status": "idle",
                        }
                    ],
                }
            ],
        },
    ]


class _FakeEventProc:
    def __init__(self, stdout: io.TextIOBase) -> None:
        self.stdout = stdout
        self.terminated = False
        self.waited = False

    def poll(self) -> int | None:
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return 0

    def kill(self) -> None:
        self.terminated = True


class TestDetectHerdrBackend(unittest.TestCase):
    def test_explicit_backend_overrides_everything(self) -> None:
        env = {"FACTORY_HERDR_BACKEND": "tui", "HERDR_ENV": "1", "HC_TERMINAL_ID": "t9"}
        self.assertEqual(detect_herdr_backend(backend="app", env=env, app_probe=lambda _: False), "app")
        self.assertEqual(detect_herdr_backend(backend="  APP ", env=env, app_probe=lambda _: False), "app")
        self.assertEqual(detect_herdr_backend(backend="tui", env={"HC_TERMINAL_ID": "t9"}, app_probe=lambda _: True), "tui")

    def test_invalid_explicit_backend_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            detect_herdr_backend(backend="tmux", env={})

    def test_auto_and_blank_backend_delegate_to_env(self) -> None:
        self.assertEqual(detect_herdr_backend(backend="auto", env={"HC_TERMINAL_ID": "t1"}), "app")
        self.assertEqual(detect_herdr_backend(backend="", env={"HC_TERMINAL_ID": "t1"}), "app")

    def test_factory_herdr_backend_env_overrides_session_vars(self) -> None:
        self.assertEqual(
            detect_herdr_backend(env={"FACTORY_HERDR_BACKEND": "app", "HERDR_ENV": "1"}),
            "app",
        )
        self.assertEqual(
            detect_herdr_backend(env={"FACTORY_HERDR_BACKEND": "tui", "HC_TERMINAL_ID": "t2"}),
            "tui",
        )

    def test_herdr_env_wins_over_hc_terminal_id(self) -> None:
        self.assertEqual(
            detect_herdr_backend(env={"HERDR_ENV": "1", "HC_TERMINAL_ID": "t2"}),
            "tui",
        )

    def test_hc_terminal_id_selects_app(self) -> None:
        self.assertEqual(detect_herdr_backend(env={"HC_TERMINAL_ID": "t2"}), "app")

    def test_existing_tui_socket_selects_tui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_file = Path(tmp) / "herdr.sock"
            sock_file.touch()
            self.assertEqual(
                detect_herdr_backend(
                    socket_path=str(sock_file),
                    env={},
                    app_probe=lambda _: True,
                ),
                "tui",
            )

    def test_live_app_probe_selects_app_when_no_tui_socket(self) -> None:
        with mock.patch.object(herdr_backends, "find_tui_socket", return_value=None):
            probed: list[str] = []

            def _probe(binary: str) -> bool:
                probed.append(binary)
                return True

            self.assertEqual(
                detect_herdr_backend(app_binary="custom-herdr-app", env={}, app_probe=_probe),
                "app",
            )
            self.assertEqual(probed, ["custom-herdr-app"])

    def test_fallback_selects_tui(self) -> None:
        with mock.patch.object(herdr_backends, "find_tui_socket", return_value=None):
            self.assertEqual(
                detect_herdr_backend(env={}, app_probe=lambda _: False),
                "tui",
            )


class TestHerdrAppBackend(unittest.TestCase):
    def setUp(self) -> None:
        self._meta_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._meta_tmp.cleanup)
        self.metadata_path = Path(self._meta_tmp.name) / "workspace-metadata" / "spaces.json"
        self.backend = HerdrAppBackend(
            app_binary="herdr-app",
            hc_binary="hc",
            metadata_path=self.metadata_path,
        )

    def test_is_inside_herdr_checks_hc_terminal_id(self) -> None:
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t7"}, clear=False):
            self.assertTrue(self.backend.is_inside_herdr())
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "   "}, clear=False):
            self.assertFalse(self.backend.is_inside_herdr())
        env_without = {k: v for k, v in os.environ.items() if k != "HC_TERMINAL_ID"}
        with mock.patch.dict(os.environ, env_without, clear=True):
            self.assertFalse(self.backend.is_inside_herdr())

    def test_can_read_agents_probes_without_changing_is_inside_herdr(self) -> None:
        env_without = {k: v for k, v in os.environ.items() if k not in ("HC_TERMINAL_ID", "FACTORY_HERDR_ATTACH")}
        with mock.patch.dict(os.environ, env_without, clear=True):
            self.assertFalse(self.backend.is_inside_herdr())
            with mock.patch.object(herdr_backends, "_probe_herdr_app", return_value=True), mock.patch.object(
                herdr_backends, "_probe_hc", return_value=False
            ):
                self.assertTrue(self.backend.can_read_agents())
            with mock.patch.object(herdr_backends, "_probe_herdr_app", return_value=False), mock.patch.object(
                herdr_backends, "_probe_hc", return_value=True
            ):
                self.assertTrue(self.backend.can_read_agents())
            with mock.patch.object(herdr_backends, "_probe_herdr_app", return_value=False), mock.patch.object(
                herdr_backends, "_probe_hc", return_value=False
            ):
                self.assertFalse(self.backend.can_read_agents())
            self.assertFalse(self.backend.is_inside_herdr())

        tui = herdr_backends.HerdrTuiBackend(socket_path=str(self.metadata_path))
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}, clear=True):
            self.assertFalse(tui.is_inside_herdr())
            with mock.patch.object(herdr_backends, "find_tui_socket", return_value=Path("/tmp/fake.sock")):
                self.assertTrue(tui.can_read_agents())
            with mock.patch.object(herdr_backends, "find_tui_socket", return_value=None):
                self.assertFalse(tui.can_read_agents())

        app_client = HerdrClient(dry_run=False, backend="app")
        with mock.patch.object(app_client.backend, "can_read_agents", return_value=True) as mock_app_can:
            self.assertTrue(app_client.can_read_agents())
            mock_app_can.assert_called_once_with()
        with mock.patch.object(app_client.backend, "can_read_agents", return_value=False) as mock_app_can:
            self.assertFalse(app_client.can_read_agents())
            mock_app_can.assert_called_once_with()

        tui_client = HerdrClient(dry_run=False, backend="tui")
        with mock.patch.object(tui_client.backend, "can_read_agents", return_value=True) as mock_tui_can:
            self.assertTrue(tui_client.can_read_agents())
            mock_tui_can.assert_called_once_with()

        legacy_client = HerdrClient(dry_run=False, backend="tui")
        legacy_backend = mock.Mock(spec=["is_inside_herdr"])
        legacy_backend.is_inside_herdr.return_value = True
        legacy_client._backend = legacy_backend
        self.assertTrue(legacy_client.can_read_agents())
        legacy_backend.is_inside_herdr.assert_called_once_with()

    def test_workspace_list_flattens_spaces(self) -> None:
        with mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": _sample_spaces()}) as run_mock:
            workspaces = self.backend.workspace_list()

        run_mock.assert_called_once_with(["herdr-app", "ls"], timeout=30.0, parse_json=True)
        self.assertEqual(
            workspaces,
            [
                {
                    "workspace_id": "sp1",
                    "number": 1,
                    "label": "factory-hq",
                    "name": "factory-hq",
                    "focused": True,
                    "pane_count": 3,
                    "tab_count": 2,
                    "active_tab_id": "tab1",
                    "folder": "/tmp/hq",
                },
                {
                    "workspace_id": "sp2",
                    "number": 2,
                    "label": "lane-1",
                    "name": "lane-1",
                    "focused": False,
                    "pane_count": 1,
                    "tab_count": 1,
                    "active_tab_id": "tab3",
                    "folder": "/tmp/wt-lane-1",
                },
            ],
        )

    def test_workspace_create_direct_result(self) -> None:
        calls: list[list[str]] = []

        def fake_run_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            calls.append(argv)
            return {"space": "sp9", "tab": "tab9", "pane": "p9", "terminal": "t9"}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_run_cli):
            res = self.backend.workspace_create("demo", cwd="/tmp/demo", focus=True)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["herdr-app", "do", "space.new"])
        self.assertEqual(json.loads(calls[0][3]), {"name": "demo", "focus": True, "folder": "/tmp/demo"})
        self.assertEqual(res["type"], "workspace_created")
        self.assertEqual(res["workspace_id"], "sp9")
        self.assertEqual(res["pane_id"], "p9")
        self.assertEqual(res["terminal_id"], "t9")
        self.assertEqual(res["workspace"], {"workspace_id": "sp9", "label": "demo", "focused": True})
        self.assertEqual(
            res["root_pane"],
            {
                "pane_id": "p9",
                "terminal_id": "t9",
                "workspace_id": "sp9",
                "tab_id": "tab9",
                "cwd": "/tmp/demo",
            },
        )

    def test_workspace_create_falls_back_to_ls_when_ids_omitted(self) -> None:
        responses = [
            {"ok": True},
            {
                "spaces": [
                    {
                        "id": "sp42",
                        "name": "demo-fallback",
                        "active": False,
                        "folder": "/tmp/demo",
                        "tabs": [
                            {
                                "id": "tab42",
                                "active": True,
                                "terminals": [{"pane": "p42", "terminal": "t42", "name": "shell"}],
                            }
                        ],
                    }
                ]
            },
        ]
        with mock.patch.object(herdr_backends, "run_cli", side_effect=responses) as run_mock:
            res = self.backend.workspace_create("demo-fallback", cwd="/tmp/demo", focus=False)

        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(res["workspace_id"], "sp42")
        self.assertEqual(res["pane_id"], "p42")
        self.assertEqual(res["terminal_id"], "t42")
        self.assertEqual(res["root_pane"]["tab_id"], "tab42")

    def test_hc_workspace_create_replaces_auto_adopted_duplicate_space(self) -> None:
        doc_state: dict[str, Any] = {"spaces": []}

        def fake_run_shell(_cwd: str | None, *, space_id: str | None = None, tab_id: str | None = None) -> str:
            # Simulate herdr-core/herdr-app auto-adopting the terminal before _hc_doc_mutate runs.
            doc_state["spaces"].append(
                {
                    "id": space_id,
                    "name": "",
                    "folder": "/tmp/demo",
                    "tabs": [
                        {
                            "id": tab_id,
                            "name": "",
                            "root": {"type": "block", "id": "adopt:p:t55", "content": {"terminal": "t55"}},
                        }
                    ],
                }
            )
            return "t55"

        def fake_doc_mutate(fn: Any) -> Any:
            return fn(doc_state)

        with (
            mock.patch.object(self.backend, "_hc_run_shell", side_effect=fake_run_shell),
            mock.patch.object(self.backend, "_hc_doc_mutate", side_effect=fake_doc_mutate),
        ):
            res = self.backend._hc_workspace_create(name="scrimmage-line-qd6x", cwd="/tmp/demo", focus=False)

        matching = [sp for sp in doc_state["spaces"] if sp.get("id") == res["workspace_id"]]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["name"], "scrimmage-line-qd6x")
        self.assertEqual(matching[0]["tabs"][0]["root"]["id"], res["pane_id"])

    def test_workspace_focus_close_and_move(self) -> None:
        seen: list[list[str]] = []

        def fake_run_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            seen.append(argv)
            if argv[2] == "space.move" and json.loads(argv[3])["id"] == "sp-bad":
                raise HerdrError("move failed")
            return {"result": {"ok": True}}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_run_cli):
            focus_res = self.backend.workspace_focus("sp1")
            close_res = self.backend.workspace_close("sp1")
            move_ok = self.backend.workspace_move("sp1", insert_index=0)
            move_fail = self.backend.workspace_move("sp-bad", insert_index=2)

        self.assertEqual(focus_res, {"ok": True})
        self.assertEqual(close_res, {"ok": True})
        self.assertTrue(move_ok)
        self.assertFalse(move_fail)
        self.assertEqual(seen[0][:3], ["herdr-app", "do", "space.select"])
        self.assertEqual(json.loads(seen[0][3]), {"id": "sp1"})
        self.assertEqual(seen[1][:3], ["herdr-app", "do", "space.close"])
        self.assertEqual(json.loads(seen[1][3]), {"id": "sp1", "confirmed": True})
        self.assertEqual(seen[2][:3], ["herdr-app", "do", "space.move"])
        self.assertEqual(json.loads(seen[2][3]), {"id": "sp1", "index": 1})
        self.assertEqual(json.loads(seen[3][3]), {"id": "sp-bad", "index": 3})

    def test_workspace_report_metadata_writes_schema_v1_without_subprocesses(self) -> None:
        with mock.patch.object(herdr_backends, "run_cli") as run_mock:
            res = self.backend.workspace_report_metadata(
                "sp1",
                source="factory-ctl",
                tokens={"factory_stats": "1/2"},
                ttl_ms=120000,
            )
        run_mock.assert_not_called()
        self.assertTrue(res["supported"])
        self.assertEqual(res["workspace_id"], "sp1")
        self.assertEqual(res["source"], "factory-ctl")
        self.assertEqual(res["tokens"], {"factory_stats": "1/2"})
        self.assertEqual(res["path"], str(self.metadata_path))

        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        entry = data["workspaces"]["sp1"]["sources"]["factory-ctl"]
        self.assertEqual(entry["tokens"], {"factory_stats": "1/2"})
        self.assertIsInstance(entry["updated_at_ms"], int)
        self.assertGreater(entry["expires_at_ms"], entry["updated_at_ms"])

    def test_workspace_report_metadata_clear_tokens_and_source_isolation(self) -> None:
        self.backend.workspace_report_metadata("sp1", source="factory-ctl", tokens={"factory_warn": "idle 6m"})
        self.backend.workspace_report_metadata("sp1", source="other-tool", tokens={"custom": "ok"})
        self.backend.workspace_report_metadata("sp2", source="factory-ctl", tokens={"factory_stats": "2/2"})

        res = self.backend.workspace_report_metadata(
            "sp1",
            source="factory-ctl",
            tokens={"factory_alert": "blocked"},
            clear_tokens=["factory_warn", "factory_stats"],
            ttl_ms=60000,
        )
        self.assertEqual(res["tokens"], {"factory_alert": "blocked"})

        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(data["workspaces"]["sp1"]["sources"]["factory-ctl"]["tokens"], {"factory_alert": "blocked"})
        self.assertEqual(data["workspaces"]["sp1"]["sources"]["other-tool"]["tokens"], {"custom": "ok"})
        self.assertEqual(data["workspaces"]["sp2"]["sources"]["factory-ctl"]["tokens"], {"factory_stats": "2/2"})

        cleared = self.backend.workspace_report_metadata(
            "sp1",
            source="factory-ctl",
            clear_tokens=["factory_alert"],
        )
        self.assertEqual(cleared["tokens"], {})
        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("factory-ctl", data["workspaces"]["sp1"]["sources"])
        self.assertEqual(data["workspaces"]["sp1"]["sources"]["other-tool"]["tokens"], {"custom": "ok"})

    def test_workspace_report_metadata_ttl_expiration_and_immediate_clear(self) -> None:
        with mock.patch.object(herdr_backends.time, "time", return_value=1000.0):
            self.backend.workspace_report_metadata("sp-old", source="factory-ctl", tokens={"factory_warn": "stale"}, ttl_ms=5000)

        with mock.patch.object(herdr_backends.time, "time", return_value=1010.0):
            self.backend.workspace_report_metadata("sp-new", source="factory-ctl", tokens={"factory_stats": "fresh"}, ttl_ms=5000)

        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("sp-old", data["workspaces"])
        self.assertIn("sp-new", data["workspaces"])

        cleared = self.backend.workspace_report_metadata("sp-new", source="factory-ctl", tokens={"factory_stats": "x"}, ttl_ms=0)
        self.assertEqual(cleared["tokens"], {})
        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("sp-new", data["workspaces"])

    def test_workspace_report_metadata_recovers_from_corrupt_file(self) -> None:
        self.metadata_path.parent.mkdir(parents=True, exist_ok=True)
        self.metadata_path.write_text("{not valid json", encoding="utf-8")

        res = self.backend.workspace_report_metadata("sp1", tokens={"factory_stats": "ok"}, ttl_ms=10000)
        self.assertTrue(res["supported"])
        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["workspaces"]["sp1"]["sources"]["factory-ctl"]["tokens"], {"factory_stats": "ok"})

    def test_workspace_report_metadata_resolves_herdr_app_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = HerdrAppBackend(app_binary="herdr-app", hc_binary="hc")
            with mock.patch.dict(os.environ, {"HERDR_APP_HOME": tmp}, clear=False):
                res = backend.workspace_report_metadata("sp-env", tokens={"factory_stats": "1/1"})
            expected_path = Path(tmp) / "workspace-metadata" / "spaces.json"
            self.assertEqual(res["path"], str(expected_path))
            self.assertTrue(expected_path.is_file())

    def test_workspace_close_cleans_up_metadata_best_effort(self) -> None:
        self.backend.workspace_report_metadata("sp1", tokens={"factory_stats": "1/1"})
        self.backend.workspace_report_metadata("sp2", tokens={"factory_stats": "2/2"})

        with mock.patch.object(herdr_backends, "run_cli", return_value={"result": {"ok": True}}):
            close_res = self.backend.workspace_close("sp1")
        self.assertEqual(close_res, {"ok": True})
        data = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("sp1", data["workspaces"])
        self.assertIn("sp2", data["workspaces"])

        with (
            mock.patch.object(herdr_backends, "run_cli", return_value={"result": {"ok": True}}),
            mock.patch.object(self.backend, "_update_metadata_store", side_effect=OSError("disk full")),
        ):
            close_res_err = self.backend.workspace_close("sp2")
        self.assertEqual(close_res_err, {"ok": True})

    def test_pane_list_split_run_and_close(self) -> None:
        with mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": _sample_spaces()}):
            all_panes = self.backend.pane_list()
            sp2_panes = self.backend.pane_list(workspace_id="sp2")

        self.assertEqual([p["pane_id"] for p in all_panes], ["p1", "p2", "p3", "p4"])
        self.assertEqual(len(sp2_panes), 1)
        self.assertEqual(sp2_panes[0]["terminal_id"], "t4")
        self.assertEqual(sp2_panes[0]["workspace_id"], "sp2")

        with self.assertRaises(ValueError):
            self.backend.pane_split("p1", direction="left")

        split_calls: list[list[str]] = []

        def fake_split(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            split_calls.append(argv)
            if argv[2] == "pane.split":
                return {"pane": "p99", "terminal": "t99"}
            return {"ok": True}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_split):
            res_no_focus = self.backend.pane_split("p1", direction="right", focus=False)
            res_focus = self.backend.pane_split("p1", direction="down", focus=True)
            close_res = self.backend.pane_close("p99")

        self.assertEqual(res_no_focus["pane_id"], "p99")
        self.assertEqual(res_no_focus["terminal_id"], "t99")
        self.assertEqual(res_focus["pane"], {"pane_id": "p99", "terminal_id": "t99"})
        self.assertEqual(close_res, {"ok": True})
        self.assertEqual(len(split_calls), 4)
        self.assertEqual(json.loads(split_calls[0][3]), {"direction": "right", "pane": "p1"})
        self.assertEqual(json.loads(split_calls[1][3]), {"direction": "down", "pane": "p1"})
        self.assertEqual(split_calls[2][:3], ["herdr-app", "do", "pane.focus"])
        self.assertEqual(json.loads(split_calls[2][3]), {"pane": "p99"})
        self.assertEqual(split_calls[3][:3], ["herdr-app", "do", "pane.close"])
        self.assertEqual(json.loads(split_calls[3][3]), {"pane": "p99"})

        # pane_run resolves pane_id -> terminal_id and retries transient errors.
        send_attempts = 0

        def fake_pane_run(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            nonlocal send_attempts
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv[:2] == ["hc", "send"]:
                send_attempts += 1
                if send_attempts == 1:
                    raise HerdrError("terminal not ready", returncode=1, stderr="not ready")
                return {"result": {"delivered": True}}
            raise AssertionError(f"Unexpected argv: {argv}")

        with (
            mock.patch.object(herdr_backends, "run_cli", side_effect=fake_pane_run),
            mock.patch.object(herdr_backends.time, "sleep") as sleep_mock,
        ):
            ran = self.backend.pane_run("p2", "echo hello")

        self.assertEqual(send_attempts, 2)
        sleep_mock.assert_called_once()
        self.assertEqual(ran["pane_id"], "p2")
        self.assertEqual(ran["terminal_id"], "t2")
        self.assertEqual(ran["command"], "echo hello")
        self.assertEqual(ran["result"], {"delivered": True})

    def test_pane_split_cwd_sends_cd_best_effort(self) -> None:
        def run_case(cwd: str | None, *, send_error: bool = False) -> tuple[dict[str, Any], list[list[str]]]:
            calls: list[list[str]] = []

            def fake_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
                calls.append(argv)
                if argv[:3] == ["herdr-app", "do", "pane.split"]:
                    return {"pane": "p99", "terminal": "t99"}
                if argv[:2] == ["hc", "send"]:
                    if send_error:
                        raise HerdrError("send failed", returncode=1, stderr="boom")
                    return {"result": {"delivered": True}}
                raise AssertionError(f"Unexpected argv: {argv}")

            with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_cli):
                res = self.backend.pane_split("p1", direction="right", cwd=cwd)
            return res, calls

        res, calls = run_case("/tmp/wt")
        self.assertEqual(res["pane_id"], "p99")
        self.assertEqual(res["terminal_id"], "t99")
        self.assertEqual(len(calls), 2)
        self.assertEqual(json.loads(calls[0][3]), {"direction": "right", "pane": "p1"})
        self.assertEqual(calls[1], ["hc", "send", "--json", "t99", "cd -- /tmp/wt"])

        _, calls = run_case("/tmp/my worktree")
        self.assertEqual(calls[1], ["hc", "send", "--json", "t99", "cd -- '/tmp/my worktree'"])

        _, calls = run_case(None)
        self.assertEqual(len(calls), 1)

        res, calls = run_case("/tmp/wt", send_error=True)
        self.assertEqual(res["pane_id"], "p99")
        self.assertEqual(res["terminal_id"], "t99")
        self.assertEqual(len(calls), 2)

    def test_agent_list_get_start_prompt_and_read(self) -> None:
        # agent_list skips bare shells (app=None, status=None, name=None) and enriches unnamed live agents from hc get
        agent_list_spaces = [
            {
                "id": "sp1",
                "name": "factory-hq",
                "active": True,
                "folder": "/tmp/hq",
                "tabs": [
                    {
                        "id": "tab1",
                        "active": True,
                        "terminals": [
                            {"pane": "p1", "terminal": "t1", "name": "ceo", "app": "antigravity", "status": "idle"},
                            {"pane": "p2", "terminal": "t2", "name": None, "app": None, "status": None},
                        ],
                    }
                ],
            },
            {
                "id": "sp2",
                "name": "lane-1",
                "active": False,
                "folder": "/tmp/wt",
                "tabs": [
                    {
                        "id": "tab2",
                        "active": True,
                        "terminals": [
                            {"pane": "p3", "terminal": "t3", "name": None, "app": None, "status": None},
                            {"pane": "p4", "terminal": "t4", "name": None, "app": "antigravity", "status": "working"},
                        ],
                    }
                ],
            },
        ]

        def fake_agent_list(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": agent_list_spaces}
            if argv == ["hc", "get", "--json", "t4"]:
                return {
                    "address": "t4",
                    "status": {"app": "antigravity", "state": "working"},
                    "labels": {"factory.agent": "build-1", "factory.kind": "agy"},
                }
            raise AssertionError(f"Unexpected argv: {argv}")

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_agent_list):
            agents = self.backend.agent_list()
        self.assertEqual([a["terminal_id"] for a in agents], ["t1", "t4"])
        self.assertEqual([a["name"] for a in agents], ["ceo", "build-1"])

        # agent_get extracts dict status.state cleanly
        def fake_agent_get(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "get", "--json", "t4"]:
                return {
                    "address": "t4",
                    "status": {"app": "antigravity", "state": "working"},
                    "labels": {"factory.agent": "build-1", "factory.kind": "claude"},
                }
            raise AssertionError(f"Unexpected argv: {argv}")

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_agent_get):
            info = self.backend.agent_get("build-1")
        self.assertEqual(info["name"], "build-1")
        self.assertEqual(info["terminal_id"], "t4")
        self.assertEqual(info["agent"], "claude")
        self.assertEqual(info["agent_status"], "working")

        # agent_start waits for status readiness and surfaces blocked startup
        start_calls: list[list[str]] = []

        def fake_agent_start(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            start_calls.append(argv)
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "get", "--json", "t4"]:
                return {"address": "t4", "status": {"app": "antigravity", "state": "idle"}, "state": "live"}
            return {"ok": True}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_agent_start):
            started = self.backend.agent_start(
                name="build-1",
                kind="agy",
                pane_id="p4",
                args=["--settings", "/tmp/my settings.json"],
                busy_delay_s=0.0,
            )

        self.assertEqual(started["type"], "agent_started")
        self.assertEqual(started["agent"]["terminal_id"], "t4")
        self.assertEqual(started["argv"], ["agy", "--settings", "/tmp/my settings.json"])
        self.assertIn(["hc", "label", "t4", "factory.agent=build-1", "factory.kind=agy"], start_calls)
        rename_calls = [c for c in start_calls if c[:3] == ["herdr-app", "do", "pane.rename"]]
        self.assertEqual(len(rename_calls), 1)
        self.assertEqual(json.loads(rename_calls[0][3]), {"pane": "p4", "name": "build-1"})
        send_calls = [c for c in start_calls if c[:2] == ["hc", "send"]]
        self.assertEqual(
            send_calls,
            [["hc", "send", "--json", "t4", f"{herdr_backends.USER_LOCAL_PATH_EXPORT}; agy --settings '/tmp/my settings.json'"]],
        )

        def fake_blocked_start(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "get", "--json", "t4"]:
                return {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"}
            return {"ok": True}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_blocked_start):
            with self.assertRaisesRegex(HerdrError, "agent_not_ready.*blocked during startup"):
                self.backend.agent_start(name="build-1", kind="agy", pane_id="p4", busy_delay_s=0.0)

        # Transient startup "blocked" blip settles to "idle" without failing agent_start
        transient_polls = iter(
            [
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "idle"}, "state": "live"},
            ]
        )

        def fake_transient_blocked_start(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "get", "--json", "t4"]:
                return next(transient_polls)
            return {"ok": True}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_transient_blocked_start), mock.patch.object(
            herdr_backends.time, "sleep", return_value=None
        ):
            recovered = self.backend.agent_start(name="build-1", kind="agy", pane_id="p4", busy_delay_s=0.0)
        self.assertEqual(recovered["type"], "agent_started")

        # agent_prompt resolves name, label fallback, pane_id, and terminal_id
        prompt_calls: list[list[str]] = []

        def fake_prompt(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "ls", "--json", "--label", "factory.agent=orch-1"]:
                return {"terminals": [{"address": "t7"}]}
            if argv[:4] == ["hc", "ls", "--json", "--label"]:
                return {"terminals": []}
            prompt_calls.append(argv)
            return {"result": {"status": "idle"}}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_prompt):
            self.backend.agent_prompt("ceo", "status?", wait=False)
            self.backend.agent_prompt("orch-1", "plan now", wait=False)
            self.backend.agent_prompt("p4", "build now", wait=True, timeout_ms=2500)
            self.backend.agent_prompt("t99", "direct", wait=False)

        self.assertEqual(
            prompt_calls,
            [
                ["hc", "send", "--json", "t1", "status?"],
                ["hc", "send", "--json", "t7", "plan now"],
                ["hc", "send", "--wait", "--timeout", "3", "--json", "t4", "build now"],
                ["hc", "send", "--json", "t99", "direct"],
            ],
        )

        # agent_read
        def fake_read(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "read", "--lines", "25", "t4"]:
                self.assertFalse(parse_json)
                return "line1\nline2\n"
            raise AssertionError(f"Unexpected argv: {argv}")

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_read):
            text = self.backend.agent_read("build-1", lines=25)
        self.assertEqual(text, "line1\nline2\n")

    def test_with_user_local_path_idempotent_and_preserves_home_var(self) -> None:
        cmd = herdr_backends.with_user_local_path("agy --mode auto")
        self.assertEqual(cmd, f"{herdr_backends.USER_LOCAL_PATH_EXPORT}; agy --mode auto")
        self.assertIn("$HOME/.local/bin", cmd)
        self.assertIn("$HOME/.gemini/antigravity-cli/bin", cmd)
        self.assertIn("$PATH", cmd)
        self.assertEqual(herdr_backends.with_user_local_path(cmd), cmd)

    def test_pane_run_leaves_arbitrary_command_verbatim(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            calls.append(argv)
            return {"ok": True}

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_run):
            self.backend.pane_run("p4", "echo hello")
        self.assertEqual(calls, [["hc", "send", "--json", "t4", "echo hello"]])

    def test_worktree_create_and_open_with_real_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test User",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test User",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, env=git_env, check=True, capture_output=True)

            wt_path = tmp_path / "worktrees" / "feat-alpha"
            app_calls: list[list[str]] = []
            real_run_cli = herdr_backends.run_cli

            def fake_run_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
                if argv and argv[0] == "git":
                    return real_run_cli(argv, timeout=timeout, parse_json=parse_json)
                app_calls.append(argv)
                if argv[:3] == ["herdr-app", "do", "space.new"]:
                    return {"space": "sp-wt", "tab": "tab-wt", "pane": "p-wt", "terminal": "t-wt"}
                if argv == ["herdr-app", "ls"]:
                    return {
                        "spaces": [
                            {
                                "id": "sp-wt",
                                "name": "feat-alpha",
                                "active": False,
                                "folder": str(wt_path),
                                "tabs": [
                                    {
                                        "id": "tab-wt",
                                        "active": True,
                                        "terminals": [{"pane": "p-wt", "terminal": "t-wt", "name": "shell"}],
                                    }
                                ],
                            }
                        ]
                    }
                if argv[:3] == ["herdr-app", "do", "space.select"]:
                    return {"ok": True}
                raise AssertionError(f"Unexpected argv: {argv}")

            with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_run_cli):
                created = self.backend.worktree_create(
                    cwd=str(repo),
                    branch="feat/alpha",
                    label="feat-alpha",
                    path=str(wt_path),
                    focus=False,
                )

                self.assertTrue(wt_path.is_dir())
                self.assertTrue((wt_path / "README.md").is_file())
                branch_check = subprocess.run(
                    ["git", "-C", str(wt_path), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(branch_check.stdout.strip(), "feat/alpha")
                self.assertEqual(created["type"], "worktree_created")
                self.assertEqual(created["path"], str(wt_path))
                self.assertEqual(created["workspace_id"], "sp-wt")
                self.assertEqual(json.loads(app_calls[0][3])["folder"], str(wt_path))

                # worktree_open by branch reuses the existing matching space without space.new.
                app_calls.clear()
                opened = self.backend.worktree_open(cwd=str(repo), branch="feat/alpha", focus=True)

            self.assertEqual(opened["type"], "worktree_opened")
            self.assertEqual(opened["workspace_id"], "sp-wt")
            self.assertEqual(opened["pane_id"], "p-wt")
            self.assertEqual(opened["terminal_id"], "t-wt")
            self.assertEqual(Path(opened["path"]).resolve(), wt_path.resolve())
            self.assertFalse(any(c[:3] == ["herdr-app", "do", "space.new"] for c in app_calls))
            self.assertTrue(any(c[:3] == ["herdr-app", "do", "space.select"] for c in app_calls))

    def test_notification_show_with_and_without_notify_send(self) -> None:
        ok_proc = subprocess.CompletedProcess(["notify-send"], 0, stdout="", stderr="")
        with (
            mock.patch.object(self.backend, "_is_herdr_app_notification_bridge_active", return_value=False),
            mock.patch.object(herdr_backends.shutil, "which", side_effect=lambda cmd: "/usr/bin/notify-send" if cmd == "notify-send" else None),
            mock.patch.object(herdr_backends.subprocess, "run", return_value=ok_proc) as sub_mock,
        ):
            res = self.backend.notification_show("Factory", body="Lane done")
        self.assertTrue(res["shown"])
        self.assertFalse(res["sound_played"])
        self.assertTrue(res["channels"]["desktop"]["shown"])
        sub_mock.assert_called_once_with(
            ["notify-send", "--app-name=Factory", "Factory", "Lane done"],
            timeout=5.0,
            capture_output=True,
            text=True,
            check=False,
        )

        fail_proc = subprocess.CompletedProcess(["notify-send"], 1, stdout="", stderr="dbus unavailable")
        with (
            mock.patch.object(self.backend, "_is_herdr_app_notification_bridge_active", return_value=False),
            mock.patch.object(herdr_backends.shutil, "which", side_effect=lambda cmd: "/usr/bin/notify-send" if cmd == "notify-send" else None),
            mock.patch.object(herdr_backends.subprocess, "run", return_value=fail_proc),
        ):
            res_fail = self.backend.notification_show("Factory", body="Lane done", sound="none")
        self.assertFalse(res_fail["shown"])
        self.assertFalse(res_fail["sound_played"])
        self.assertFalse(res_fail["channels"]["desktop"]["shown"])
        self.assertIn("dbus unavailable", res_fail["reason"])

        with (
            mock.patch.object(self.backend, "_is_herdr_app_notification_bridge_active", return_value=False),
            mock.patch.object(herdr_backends.shutil, "which", return_value=None),
        ):
            res_missing = self.backend.notification_show("Factory", body="Lane done")
        self.assertFalse(res_missing["shown"])
        self.assertEqual(res_missing["reason"], "notify-send missing")

    def test_notification_show_herdr_app_bridge_and_host_sound_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_home = Path(tmp) / "herdr-app"
            mod_file = app_home / "mods" / "spaces-plus" / "main.js"
            mod_file.parent.mkdir(parents=True, exist_ok=True)
            mod_file.write_text("// mod", encoding="utf-8")
            meta_file = app_home / "workspace-metadata" / "spaces.json"
            backend = HerdrAppBackend(metadata_path=meta_file)

            with (
                mock.patch.object(herdr_backends, "_probe_herdr_app", return_value=True),
                mock.patch.object(herdr_backends.shutil, "which", return_value=None),
                mock.patch.object(herdr_backends.subprocess, "run") as sub_mock,
            ):
                res = backend.notification_show("Escalate lane", body="Need decision", sound="request")

            self.assertTrue(res["shown"])
            self.assertTrue(res["sound_played"])
            self.assertTrue(res["channels"]["herdr_app"]["queued"])
            self.assertEqual(res["channels"]["sound"]["backend"], "herdr-app")
            sub_mock.assert_not_called()

            notif_doc = json.loads((app_home / "workspace-metadata" / "notifications.json").read_text(encoding="utf-8"))
            self.assertEqual(len(notif_doc["notifications"]), 1)
            entry = notif_doc["notifications"][0]
            self.assertEqual(entry["title"], "Escalate lane")
            self.assertEqual(entry["body"], "Need decision")
            self.assertEqual(entry["sound"], "request")
            self.assertEqual(entry["level"], "error")
            self.assertEqual(entry["space_name"], "factory-hq")

        ok_proc = subprocess.CompletedProcess(["canberra-gtk-play"], 0, stdout="", stderr="")
        with (
            mock.patch.object(self.backend, "_is_herdr_app_notification_bridge_active", return_value=False),
            mock.patch.object(
                herdr_backends.shutil,
                "which",
                side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("notify-send", "canberra-gtk-play") else None,
            ),
            mock.patch.object(herdr_backends.subprocess, "run", return_value=ok_proc) as sub_mock,
        ):
            res_fb = self.backend.notification_show("Need input", body="Check", sound="request")
        self.assertTrue(res_fb["shown"])
        self.assertTrue(res_fb["sound_played"])
        self.assertEqual(res_fb["channels"]["sound"]["backend"], "canberra-gtk-play")
        self.assertEqual(
            sub_mock.call_args_list[0].args[0],
            ["notify-send", "--app-name=Factory", "-u", "critical", "Need input", "Check"],
        )
        self.assertEqual(sub_mock.call_args_list[1].args[0], ["canberra-gtk-play", "-i", "dialog-warning"])

        paplay_ok = subprocess.CompletedProcess(["paplay"], 0, stdout="", stderr="")
        with (
            mock.patch.object(self.backend, "_is_herdr_app_notification_bridge_active", return_value=False),
            mock.patch.object(
                herdr_backends.shutil,
                "which",
                side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("notify-send", "paplay") else None,
            ),
            mock.patch.object(herdr_backends.Path, "is_file", return_value=True),
            mock.patch.object(herdr_backends.subprocess, "run", return_value=paplay_ok) as paplay_mock,
        ):
            res_pa = self.backend.notification_show("Done", body="Merged", sound="done")
        self.assertTrue(res_pa["shown"])
        self.assertTrue(res_pa["sound_played"])
        self.assertEqual(res_pa["channels"]["sound"]["backend"], "paplay")
        self.assertEqual(
            paplay_mock.call_args_list[1].args[0],
            ["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
        )

    def test_subscribe_events_streams_filters_and_stops_cleanly(self) -> None:
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")

        class FakeProc:
            def __init__(self, stdout: io.TextIOBase) -> None:
                self.stdout = stdout
                self.terminated = False
                self.waited = False

            def poll(self) -> int | None:
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int:
                self.waited = True
                return 0

            def kill(self) -> None:
                self.terminated = True

        fake_proc = FakeProc(reader)
        received: list[dict[str, Any]] = []
        stop_event = threading.Event()
        popen_cmd: list[str] = []

        def on_event(ev: dict[str, Any]) -> None:
            received.append(ev)
            if len(received) == 2:
                stop_event.set()

        def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
            popen_cmd.extend(cmd)
            return fake_proc

        # Write 3 events: t1 (keep), t3 (filter out), t4 (keep + trigger stop).
        writer.write(json.dumps({"terminal": "t1", "type": "status", "status": "working"}) + "\n")
        writer.write(json.dumps({"terminal": "t3", "type": "status", "status": "idle"}) + "\n")
        writer.write(json.dumps({"address": "t4", "type": "status", "status": "idle"}) + "\n")
        writer.flush()
        writer.close()

        with (
            mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": _sample_spaces()}),
            mock.patch.object(herdr_backends.subprocess, "Popen", side_effect=fake_popen),
        ):
            ok = self.backend.subscribe_events(["p1", "build-1"], on_event, stop_event)

        self.assertTrue(ok)
        self.assertEqual(popen_cmd, ["hc", "events", "--json"])
        self.assertEqual(
            received,
            [
                {"terminal": "t1", "type": "status", "status": "working"},
                {"address": "t4", "type": "status", "status": "idle"},
            ],
        )
        self.assertTrue(fake_proc.terminated)
        self.assertTrue(fake_proc.waited)

    def test_subscribe_events_dynamic_targets_refresh_without_terminal_flag(self) -> None:
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")
        fake_proc = _FakeEventProc(reader)
        received: list[dict[str, Any]] = []
        stop_event = threading.Event()
        popen_cmd: list[str] = []
        resolve_calls = 0

        def pane_ids() -> list[str]:
            nonlocal resolve_calls
            resolve_calls += 1
            return ["p1"] if resolve_calls == 1 else ["p1", "p2"]

        def on_event(ev: dict[str, Any]) -> None:
            received.append(ev)
            if len(received) == 2:
                stop_event.set()

        def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeEventProc:
            popen_cmd.extend(cmd)
            return fake_proc

        writer.write(json.dumps({"terminal": "t1", "type": "status", "status": "working"}) + "\n")
        writer.write(json.dumps({"terminal": "t3", "type": "status", "status": "idle"}) + "\n")
        writer.write(json.dumps({"terminal": "t2", "type": "status", "status": "working"}) + "\n")
        writer.flush()
        writer.close()

        with (
            mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": _sample_spaces()}),
            mock.patch.object(herdr_backends.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(herdr_backends, "SUBSCRIBE_TARGET_REFRESH_S", 0.0),
        ):
            ok = self.backend.subscribe_events(pane_ids, on_event, stop_event)

        self.assertTrue(ok)
        self.assertEqual(popen_cmd, ["hc", "events", "--json"])
        self.assertGreaterEqual(resolve_calls, 2)
        self.assertEqual([ev["terminal"] for ev in received], ["t1", "t2"])
        self.assertTrue(fake_proc.terminated)
        self.assertTrue(fake_proc.waited)

    def test_subscribe_events_static_single_pane_keeps_terminal_flag(self) -> None:
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")
        fake_proc = _FakeEventProc(reader)
        received: list[dict[str, Any]] = []
        stop_event = threading.Event()
        popen_cmd: list[str] = []

        def on_event(ev: dict[str, Any]) -> None:
            received.append(ev)
            stop_event.set()

        def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeEventProc:
            popen_cmd.extend(cmd)
            return fake_proc

        writer.write(json.dumps({"terminal": "t1", "type": "status", "status": "working"}) + "\n")
        writer.flush()
        writer.close()

        with (
            mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": _sample_spaces()}),
            mock.patch.object(herdr_backends.subprocess, "Popen", side_effect=fake_popen),
        ):
            ok = self.backend.subscribe_events(["p1"], on_event, stop_event)

        self.assertTrue(ok)
        self.assertEqual(popen_cmd, ["hc", "events", "--json", "--terminal", "t1"])
        self.assertEqual(len(received), 1)

    def test_factory_ctl_sub_loop_passes_callable_pane_ids(self) -> None:
        cli = _load_factory_ctl_module()
        subscribed: list[Any] = []

        def fake_subscribe(pane_ids: Any, _on_event: Any, stop: threading.Event) -> bool:
            subscribed.append(pane_ids)
            stop.set()
            return True

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            lane = mock.Mock(orch_pane="p1", brain_pane=None, build_pane=None)
            ctl = mock.Mock()
            ctl.dry_run = False
            ctl.ledger.db_path = db_path
            ctl.ledger.list_lanes.return_value = [lane]
            ctl.ledger.list_events.return_value = []
            ctl.herdr.is_inside_herdr.return_value = False
            ctl.herdr.subscribe_events.side_effect = fake_subscribe
            args = mock.Mock()
            args.once = False
            args.quiet = True
            args.interval = 0.05
            args.sort = "urgency"
            args.filter = "all"
            args.backend = None
            args.db = str(db_path)
            args.plain = True
            with (
                mock.patch.object(cli, "_make_controller", return_value=ctl),
                mock.patch.object(cli, "acquire_watch_lock", return_value=7),
                mock.patch.object(cli, "release_watch_lock"),
                mock.patch.object(cli, "_source_fingerprint", return_value="fp"),
                mock.patch.object(cli, "emit_self_resume"),
                mock.patch.object(cli, "clear_self_resume"),
                mock.patch.object(cli.sys.stdout, "isatty", return_value=False),
            ):
                rc = cli.cmd_watch(args)

        self.assertEqual(rc, 0)
        self.assertTrue(subscribed)
        self.assertTrue(callable(subscribed[0]))
        self.assertEqual(subscribed[0](), ["p1"])

    def test_wait_for_agent_ready_allows_non_genuine_agy_banner_to_settle_idle(self) -> None:
        polls = iter(
            [
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "idle"}, "state": "live"},
            ]
        )
        banner = (
            "Auto is now the default agent mode\n"
            "esc to dismiss\n"
            "> Auto mode: edits & safe commands auto-approved\n"
            "0/1048k\n"
        )

        def fake_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {"ok": True, "result": next(polls)}
            if argv == ["read", "--lines", "40", "t4"]:
                return banner
            return {"ok": True}

        clock = iter([0.0, 0.0, 0.0, 3.0, 3.0, 4.0, 4.0, 4.0])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock, 4.0)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            self.backend._wait_for_agent_ready("brain-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

    def test_wait_for_agent_ready_fails_fast_on_genuine_trust_or_permission_prompt(self) -> None:
        trust_prompt = (
            "Do you trust the contents of this project?\n"
            "❯ Yes, I trust this folder\n"
            "↑/↓ navigate · enter confirm\n"
        )

        def fake_trust_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {"ok": True, "result": {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"}}
            if argv == ["read", "--lines", "40", "t4"]:
                return trust_prompt
            return {"ok": True}

        clock_trust = iter([0.0, 0.0, 0.0, 2.5, 2.5])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_trust_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_trust, 2.5)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(HerdrError, "agent_not_ready.*blocked during startup"):
                self.backend._wait_for_agent_ready("brain-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

        def fake_perm_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {
                    "ok": True,
                    "result": {"address": "t4", "status": {"app": "antigravity", "state": "blocked", "kind": "permission"}, "state": "live"},
                }
            raise AssertionError("hc read should not be needed for kind=permission")

        clock_perm = iter([0.0, 0.0, 0.0, 2.5, 2.5])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_perm_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_perm, 2.5)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(HerdrError, "agent_not_ready.*blocked during startup"):
                self.backend._wait_for_agent_ready("brain-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

    def test_wait_for_agent_ready_agy164_chrome_trust_kind_and_summary(self) -> None:
        polls = iter(
            [
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"},
                {"address": "t4", "status": {"app": "antigravity", "state": "idle"}, "state": "live"},
            ]
        )
        chrome = (
            "╭──────────────────────────╮\n"
            "┃ AGY 1.6.4 Promo          ┃\n"
            "╰──────────────────────────╯\n"
            "❯\n"
            "repo | [insert] | 0k/1048k\n"
            "? for shortcuts\n"
        )

        def fake_chrome_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {"ok": True, "result": next(polls)}
            if argv == ["read", "--lines", "40", "t4"]:
                return chrome
            return {"ok": True}

        clock_chrome = iter([0.0, 0.0, 0.0, 3.0, 3.0, 4.0, 4.0, 4.0])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_chrome_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_chrome, 4.0)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            self.backend._wait_for_agent_ready("build-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

        def fake_trust_kind_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {
                    "ok": True,
                    "result": {"address": "t4", "status": {"app": "antigravity", "state": "blocked", "kind": "trust"}, "state": "live"},
                }
            raise AssertionError("hc read should not be called for kind=trust")

        clock_trust_kind = iter([0.0, 0.0, 0.0, 2.5, 2.5])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_trust_kind_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_trust_kind, 2.5)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(HerdrError, r"agent_not_ready: build-1 blocked during startup"):
                self.backend._wait_for_agent_ready("build-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

        trust_prompt = (
            "Do you trust the contents of this project?\n"
            "❯ Yes, I trust this folder\n"
            "↑/↓ navigate · enter confirm\n"
        )

        def fake_trust_summary_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {"ok": True, "result": {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"}}
            if argv == ["read", "--lines", "40", "t4"]:
                return trust_prompt
            return {"ok": True}

        clock_summary = iter([0.0, 0.0, 0.0, 2.5, 2.5])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_trust_summary_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_summary, 2.5)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(
                HerdrError,
                r"agent_not_ready: build-1 blocked during startup \(Do you trust the contents of this project\?",
            ):
                self.backend._wait_for_agent_ready("build-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

    def test_wait_for_agent_ready_fails_safe_when_non_genuine_banner_never_settles(self) -> None:
        banner = "Auto is now the default agent mode\nesc to dismiss\n0/1048k\n"

        def fake_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["get", "--json", "t4"]:
                return {"ok": True, "result": {"address": "t4", "status": {"app": "antigravity", "state": "blocked"}, "state": "live"}}
            if argv == ["read", "--lines", "40", "t4"]:
                return banner
            return {"ok": True}

        clock = iter([0.0, 0.0, 0.0, 3.0, 3.0, 11.0, 11.0])
        with (
            mock.patch.object(self.backend, "_hc", side_effect=fake_hc),
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock, 11.0)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(HerdrError, "agent_not_ready.*blocked during startup"):
                self.backend._wait_for_agent_ready("brain-1", "t4", 30000, blocked_grace_s=2.0, non_genuine_blocked_grace_s=10.0)

    def test_wait_for_agent_ready_waits_for_agy_experiments_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli-20261217_170000.log"
            log_path.write_text("I1217 17:00:00.100 1 common.go:151] Launching CLI mode\n", encoding="utf-8")
            poll_count = 0

            def fake_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
                nonlocal poll_count
                if argv == ["get", "--json", "t4"]:
                    poll_count += 1
                    if poll_count >= 3:
                        log_path.write_text(
                            "I1217 17:00:00.100 1 common.go:151] Launching CLI mode\n"
                            "I1217 17:00:04.200 223 experiment_manager.go:93] Experiments refreshed after login\n",
                            encoding="utf-8",
                        )
                    return {
                        "ok": True,
                        "result": {
                            "address": "t4",
                            "pid": 1000,
                            "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy", "--sandbox"]},
                            "status": {"app": "antigravity", "state": "idle"},
                            "state": "live",
                        },
                    }
                return {"ok": True}

            clock_vals = iter([0.0, 0.0, 0.5, 0.5, 1.0, 1.0, 1.5, 1.5, 2.0, 2.0])
            with (
                mock.patch.object(self.backend, "_hc", side_effect=fake_hc),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_vals, 2.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                self.backend._wait_for_agent_ready("brain-1", "t4", 30000, agent_kind="agy", experiment_timeout_s=15.0)
            self.assertGreaterEqual(poll_count, 3)

    def test_wait_for_agy_experiments_ready_aborts_on_permission_block_or_remote_machine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli-20261217_170001.log"
            log_path.write_text("I1217 17:00:00.100 1 common.go:151] Launching CLI mode\n", encoding="utf-8")
            polls = iter(
                [
                    {
                        "address": "t4",
                        "pid": 1000,
                        "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy"]},
                        "status": {"app": "antigravity", "state": "idle"},
                        "state": "live",
                    },
                    {
                        "address": "t4",
                        "pid": 1000,
                        "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy"]},
                        "status": {"app": "antigravity", "state": "blocked", "kind": "permission"},
                        "state": "live",
                    },
                ]
            )

            def fake_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
                if argv == ["get", "--json", "t4"]:
                    return {"ok": True, "result": next(polls)}
                return {"ok": True}

            clock_vals = iter([0.0, 0.0, 0.5, 0.5, 1.0, 1.0])
            with (
                mock.patch.object(self.backend, "_hc", side_effect=fake_hc),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_vals, 1.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                with self.assertRaisesRegex(HerdrError, "agent_not_ready.*blocked during startup"):
                    self.backend._wait_for_agent_ready("brain-1", "t4", 30000, agent_kind="agy", experiment_timeout_s=15.0)

        remote_backend = HerdrAppBackend(machine="bay-claw")
        remote_raw = {
            "address": "t9",
            "pid": 4242,
            "foreground": {"name": "agy", "pid": 4243, "argv": ["agy"]},
            "status": {"app": "antigravity", "state": "idle"},
            "state": "live",
        }
        remote_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5])
        with (
            mock.patch.object(remote_backend, "_hc", return_value={"ok": True, "result": remote_raw}),
            mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path") as mock_resolve,
            mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(remote_clock, 1.5)),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            remote_backend._wait_for_agent_ready("brain-1", "t9", 30000, agent_kind="agy", experiment_timeout_s=1.0)
            mock_resolve.assert_not_called()
            self.assertTrue(remote_backend.is_agy_bootstrap_ready("t9"))

    def test_wait_for_agent_ready_requires_model_propagation_and_raises_on_bootstrap_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli-20261218_180923.log"
            log_path.write_text("I1218 18:09:23.900 1 common.go:151] Launching CLI mode\n", encoding="utf-8")
            poll_count = 0

            def fake_hc(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
                nonlocal poll_count
                if argv == ["get", "--json", "t4"]:
                    poll_count += 1
                    if poll_count == 2:
                        log_path.write_text(
                            "I1218 18:09:23.900 1 common.go:151] Launching CLI mode\n"
                            "I1218 18:09:26.000 223 experiment_manager.go:94] Experiments refreshed after login\n",
                            encoding="utf-8",
                        )
                    elif poll_count >= 4:
                        log_path.write_text(
                            "I1218 18:09:23.900 1 common.go:151] Launching CLI mode\n"
                            "I1218 18:09:26.000 223 experiment_manager.go:94] Experiments refreshed after login\n"
                            'I1218 18:09:27.000 4089 model_config_manager.go:410] Propagating selected model override to backend: label="Gemini 4 Hydrogen (High)"\n',
                            encoding="utf-8",
                        )
                    return {
                        "ok": True,
                        "result": {
                            "address": "t4",
                            "pid": 1000,
                            "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy", "--model", "gemini-4-hydrogen-high"]},
                            "status": {"app": "antigravity", "state": "idle"},
                            "state": "live",
                        },
                    }
                return {"ok": True}

            clock_vals = iter([0.0, 0.0, 0.5, 0.5, 1.0, 1.0, 1.5, 1.5, 2.0, 2.0, 2.5, 2.5])
            with (
                mock.patch.object(self.backend, "_hc", side_effect=fake_hc),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(clock_vals, 2.5)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                self.backend._wait_for_agent_ready(
                    "brain-1",
                    "t4",
                    30000,
                    agent_kind="agy",
                    experiment_timeout_s=15.0,
                    require_model=True,
                )
            self.assertGreaterEqual(poll_count, 4)

            log_path.write_text("I1218 18:09:23.900 1 common.go:151] Launching CLI mode\n", encoding="utf-8")
            raw_idle = {
                "address": "t4",
                "pid": 1000,
                "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy", "--model", "gemini-4-hydrogen-high"]},
                "status": {"app": "antigravity", "state": "idle"},
                "state": "live",
            }
            timeout_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5])
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(timeout_clock, 2.5)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                self.assertFalse(self.backend.is_agy_bootstrap_ready("t4", require_model=True))
                with self.assertRaisesRegex(HerdrError, "agent_not_ready.*agy bootstrap incomplete"):
                    self.backend._wait_for_agent_ready(
                        "brain-1",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=1.0,
                        require_model=True,
                    )

            log_path.write_text(
                "I1218 18:14:08.681 4089 model_config_manager.go:410] Propagating selected model override to backend: label=\"Gemini 4 Hydrogen (High)\"\n"
                "I1218 18:14:09.543 233 experiment_manager.go:94] Experiments refreshed after login\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
            ):
                self.assertTrue(self.backend.is_agy_bootstrap_ready("t4", require_model=True))

    def test_agy_bootstrap_requires_set_cycle_mode_auto_when_auto_mode_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli-20261219_102521.log"
            raw_idle = {
                "address": "t4",
                "pid": 1000,
                "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy", "--mode", "auto"]},
                "status": {"app": "antigravity", "state": "idle"},
                "state": "live",
            }
            ccpa_fallback_log = (
                "I1219 10:25:21.719 1 overrides.go:82] --mode: overriding agent mode to auto\n"
                "I1219 10:25:21.719 1 manager.go:2163] SetCycleMode called: \n"
                'I1219 10:25:24.562 364 model_config_manager.go:410] Propagating selected model override to backend: label="Gemini Helium (High)"\n'
                'W1219 10:29:27.711 857 aicode_fallback.go:117] AICode request for fetch_config failed; falling back to CCPA\n'
                "I1219 10:29:28.298 175 experiment_manager.go:118] Experiments refreshed after login\n"
            )
            log_path.write_text(ccpa_fallback_log, encoding="utf-8")
            timeout_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5])
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(timeout_clock, 2.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                st = self.backend.agy_bootstrap_status("t4", require_model=True)
                self.assertFalse(st["ready"])
                self.assertTrue(st["experiments_refreshed"])
                self.assertTrue(st["model_propagated"])
                self.assertEqual(st["auto_mode"], "missing")
                self.assertTrue(st["ccpa_fallback"])
                self.assertFalse(self.backend.is_agy_bootstrap_ready("t4", require_model=True))
                with self.assertRaisesRegex(HerdrError, "agent_not_ready.*agy bootstrap incomplete.*auto mode not active"):
                    self.backend._wait_for_agent_ready(
                        "build-1",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=1.0,
                        require_model=True,
                    )

            log_path.write_text(
                ccpa_fallback_log + "I1219 10:29:28.305 175 admin_controls_manager.go:145] SetCycleMode called: auto\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
            ):
                st_ok = self.backend.agy_bootstrap_status("t4", require_model=True)
                self.assertTrue(st_ok["ready"])
                self.assertEqual(st_ok["auto_mode"], "active")
                self.assertTrue(self.backend.is_agy_bootstrap_ready("t4", require_model=True))

            log_path.write_text(
                "I1219 10:25:21.719 1 overrides.go:82] --mode: overriding agent mode to accept-edits\n"
                'I1219 10:25:24.562 364 model_config_manager.go:410] Propagating selected model override to backend: label="Gemini Helium (High)"\n'
                "I1219 10:25:25.000 175 experiment_manager.go:118] Experiments refreshed after login\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
            ):
                st_other = self.backend.agy_bootstrap_status("t4", require_model=True)
                self.assertTrue(st_other["ready"])
                self.assertEqual(st_other["auto_mode"], "not_requested")

            client = HerdrClient(dry_run=False, backend="app")
            expected = {
                "ready": False,
                "experiments_refreshed": True,
                "model_propagated": True,
                "auto_mode": "missing",
                "ccpa_fallback": True,
                "model_resolution_errors": 0,
                "network_timeouts": 0,
                "log_readable": True,
            }
            with mock.patch.object(client.backend, "agy_bootstrap_status", return_value=expected) as mock_st:
                self.assertEqual(client.agy_bootstrap_status("t4", require_model=True), expected)
                mock_st.assert_called_once_with("t4", require_model=True, require_auto_mode=None)

            tls_stalled_log = (
                "E1221 08:55:40.103 1 common.go:373] failed to apply model override: "
                "model gemini-4-neon-high is not recognized as a known model or custom model in settings\n"
                'W1221 08:55:50.153 337 cache.go:303] Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": '
                "net/http: TLS handshake timeout\n"
                "W1221 08:55:50.153 443 model_config_manager.go:107] Failed to resolve model flag gemini-4-neon-high: "
                "model gemini-4-neon-high is not recognized as a known model or custom model in settings\n"
                "I1221 08:55:52.018 184 experiment_manager.go:118] Experiments refreshed after login\n"
            )
            log_path.write_text(tls_stalled_log, encoding="utf-8")
            stalled_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5])
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(stalled_clock, 2.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                st_stalled = self.backend.agy_bootstrap_status("t4", require_model=True)
                self.assertFalse(st_stalled["ready"])
                self.assertEqual(st_stalled["model_resolution_errors"], 2)
                self.assertEqual(st_stalled["network_timeouts"], 1)
                with self.assertRaisesRegex(
                    HerdrError,
                    r"agent_not_ready.*model/experiments not ready \[model_errors=2, network_timeouts=1\]",
                ):
                    self.backend._wait_for_agent_ready(
                        "ceo",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=1.0,
                        require_model=True,
                    )

            log_path.write_text(
                tls_stalled_log
                + 'I1221 08:56:49.031 919 model_config_manager.go:410] Propagating selected model override to backend: label="Gemini Neon (High)"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(self.backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(self.backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
            ):
                st_recovered = self.backend.agy_bootstrap_status("t4", require_model=True)
                self.assertTrue(st_recovered["ready"])
                self.assertEqual(st_recovered["model_resolution_errors"], 2)
                self.assertEqual(st_recovered["network_timeouts"], 1)


class TestHerdrClientFacadeAndIntegration(unittest.TestCase):
    def test_dry_run_parity_between_app_and_tui_backends(self) -> None:
        app_client = HerdrClient(dry_run=True, backend="app")
        tui_client = HerdrClient(dry_run=True, backend="tui")

        self.assertEqual(app_client.backend_name, "app")
        self.assertEqual(tui_client.backend_name, "tui")
        self.assertIsInstance(app_client.backend, HerdrAppBackend)
        self.assertIsInstance(tui_client.backend, HerdrTuiBackend)

        stop = threading.Event()
        calls = [
            lambda c: c.can_read_agents(),
            lambda c: c.workspace_list(),
            lambda c: c.workspace_create("demo", cwd="/tmp/demo", focus=True),
            lambda c: c.workspace_focus("w1"),
            lambda c: c.workspace_close("w1"),
            lambda c: c.workspace_move("w1", insert_index=0),
            lambda c: c.workspace_report_metadata("w1", tokens={"k": "v"}),
            lambda c: c.worktree_create(cwd="/tmp/repo", branch="feat/a", label="feat-a"),
            lambda c: c.worktree_open(cwd="/tmp/repo", branch="feat/a"),
            lambda c: c.pane_list("w1"),
            lambda c: c.pane_split("w1:p1", direction="right", focus=True),
            lambda c: c.pane_run("w1:p2", "echo ok"),
            lambda c: c.pane_close("w1:p2"),
            lambda c: c.agent_list(),
            lambda c: c.agent_get("ceo"),
            lambda c: c.agent_start("ceo", "pi", "w1:p1", args=["--model", "test"]),
            lambda c: c.agent_prompt("ceo", "hi", wait=True),
            lambda c: c.agent_read("ceo", lines=10),
            lambda c: c.notification_show("title", body="body"),
            lambda c: c.subscribe_events(["w1:p1"], lambda _: None, stop),
        ]
        for fn in calls:
            self.assertEqual(fn(app_client), fn(tui_client))

    def test_subclass_overriding_run_keeps_tui_delegation(self) -> None:
        seen_args: list[list[str]] = []

        class RecordingClient(HerdrClient):
            def _run(self, args: list[str], timeout: float | None = 30.0) -> dict[str, Any]:
                seen_args.append(args)
                return {
                    "result": {
                        "workspaces": [{"workspace_id": "w9", "label": "from-subclass"}],
                    }
                }

        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t5"}, clear=False):
            client = RecordingClient(dry_run=False)

        self.assertEqual(client.backend_name, "tui")
        workspaces = client.workspace_list()
        self.assertEqual(workspaces, [{"workspace_id": "w9", "label": "from-subclass"}])
        self.assertEqual(seen_args, [["workspace", "list"]])

    def test_herdr_client_exposes_all_backend_public_methods(self) -> None:
        backend_methods = {
            name
            for name, value in vars(HerdrBackend).items()
            if not name.startswith("_") and callable(value)
        }
        client_missing = sorted(
            name for name in backend_methods if not callable(getattr(HerdrClient, name, None))
        )
        self.assertEqual(client_missing, [])

    def test_factory_ctl_backend_flag_and_status(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()

        for choice in ("auto", "tui", "app"):
            parsed = parser.parse_args(["--backend", choice, "status"])
            self.assertEqual(parsed.backend, choice)

        with mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--backend", "invalid", "status"])

        app_client = ctl_mod._make_herdr_client(dry_run=True, backend="app")
        self.assertEqual(app_client.backend_name, "app")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "factory.db"
            with mock.patch("lib.fleet.run_cli", side_effect=AssertionError("hc must not run in dry-run")):
                buf = io.StringIO()
                with mock.patch("sys.stdout", new=buf):
                    rc = ctl_mod.main(["--backend", "app", "--dry-run", "--db", str(db_path), "status", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertIn("lanes", payload)

                text_buf = io.StringIO()
                with mock.patch("sys.stdout", new=text_buf):
                    rc_text = ctl_mod.main(["--backend", "app", "--dry-run", "--db", str(db_path), "status"])
                self.assertEqual(rc_text, 0)
                self.assertTrue(text_buf.getvalue().strip())

            dry_client = HerdrClient(dry_run=True, backend="app")
            with (
                mock.patch.object(ctl_mod, "_make_herdr_client", return_value=dry_client) as mock_make_dry,
                mock.patch("lib.fleet.run_cli", side_effect=AssertionError("hc must not run in dry-run")),
            ):
                self.assertEqual(ctl_mod._herdr_agent_snapshot(backend="app", dry_run=True), ({}, False, ""))
                self.assertEqual(ctl_mod._herdr_agent_statuses(backend="app", dry_run=True), {})
                self.assertEqual(ctl_mod._collect_raw_live_agents(backend="app", dry_run=True), [])
                self.assertEqual(
                    mock_make_dry.call_args_list,
                    [
                        mock.call(dry_run=True, backend="app"),
                        mock.call(dry_run=True, backend="app"),
                        mock.call(dry_run=True, backend="app"),
                    ],
                )

            live_client = HerdrClient(dry_run=False, backend="app")
            with (
                mock.patch.object(ctl_mod, "_make_herdr_client", return_value=live_client),
                mock.patch.object(ctl_mod, "list_fleet_agents", side_effect=lambda **kw: kw["local_fallback_fn"]()),
                mock.patch.object(live_client.backend, "can_read_agents", return_value=True) as mock_can,
                mock.patch.object(
                    live_client.backend,
                    "agent_list",
                    return_value=[{"pane_id": "t1", "name": "worker-1", "agent_status": "working"}],
                ) as mock_list,
            ):
                statuses, ceo_blocked, ceo_detail = ctl_mod._herdr_agent_snapshot(backend="app")
                self.assertEqual(statuses, {"t1": "working"})
                self.assertFalse(ceo_blocked)
                self.assertEqual(ceo_detail, "")
                raw_agents = ctl_mod._collect_raw_live_agents(backend="app", local_only=True)
                self.assertEqual(raw_agents, [{"pane_id": "t1", "name": "worker-1", "agent_status": "working"}])
                self.assertEqual(mock_can.call_count, 2)
                self.assertEqual(mock_list.call_count, 2)

            with (
                mock.patch.object(ctl_mod, "_make_herdr_client", return_value=live_client),
                mock.patch.object(live_client.backend, "can_read_agents", return_value=False) as mock_can_false,
                mock.patch.object(live_client.backend, "agent_list") as mock_list_false,
            ):
                self.assertEqual(ctl_mod._herdr_agent_snapshot(backend="app"), ({}, False, ""))
                mock_can_false.assert_called_once_with()
                mock_list_false.assert_not_called()

    def test_factory_ctl_agent_and_notify_subcommands(self) -> None:
        ctl_mod = _load_factory_ctl_module()

        for argv in (
            ["--backend", "app", "--dry-run", "agent", "list", "--json"],
            ["--backend", "app", "--dry-run", "agent", "get", "ceo", "--json"],
            ["--backend", "app", "--dry-run", "agent", "read", "ceo", "--lines", "15"],
            ["--backend", "app", "--dry-run", "agent", "prompt", "ceo", ".factory/plan.md plan"],
            ["--backend", "app", "--dry-run", "notify", "Factory", "--body", "Check", "--sound", "request"],
        ):
            buf = io.StringIO()
            with mock.patch("sys.stdout", new=buf):
                rc = ctl_mod.main(argv)
            self.assertEqual(rc, 0, msg=f"Failed argv={argv}")
            self.assertTrue(buf.getvalue().strip(), msg=f"Empty stdout for argv={argv}")

    def test_pane_list_enriches_hq_titles_and_subscribe_events_skips_snapshot(self) -> None:
        backend = HerdrAppBackend()
        spaces = [
            {
                "id": "sp-hq",
                "name": "factory-hq",
                "active": True,
                "folder": "/tmp/hq",
                "tabs": [
                    {
                        "id": "tb-1",
                        "active": True,
                        "terminals": [
                            {"pane": "p-ceo", "terminal": "t1", "name": None, "app": "antigravity", "status": "idle"},
                            {"pane": "p-watch", "terminal": "t2", "name": None, "app": None, "status": None},
                        ],
                    }
                ],
            }
        ]
        hc_calls: list[list[str]] = []

        def fake_run_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": spaces}
            if argv[:3] == ["hc", "get", "--json"]:
                hc_calls.append(argv)
                return {"address": argv[3], "title": "factory-ctl watch"}
            raise AssertionError(f"Unexpected argv: {argv}")

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_run_cli):
            unfiltered = backend.pane_list()
            self.assertEqual(hc_calls, [])
            self.assertEqual(unfiltered[1]["terminal_title"], "")

            hq_panes = backend.pane_list(workspace_id="sp-hq")
            self.assertEqual(hc_calls, [["hc", "get", "--json", "t2"]])
            self.assertEqual(hq_panes[1]["terminal_title_stripped"], "factory-ctl watch")

        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "r", encoding="utf-8")
        writer = os.fdopen(w_fd, "w", encoding="utf-8")

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = reader
                self._terminated = False

            def poll(self) -> int | None:
                return 0 if self._terminated else None

            def terminate(self) -> None:
                self._terminated = True

            def wait(self, timeout: float | None = None) -> int:
                return 0

        proc = FakeProc()
        received: list[dict[str, Any]] = []
        stop = threading.Event()

        def on_event(ev: dict[str, Any]) -> None:
            received.append(ev)
            stop.set()

        def feeder() -> None:
            writer.write(json.dumps({"channel": None, "seq": 1, "terminals": [{"address": "t1"}]}) + "\n")
            writer.write(json.dumps({"type": "status", "terminal": {"address": "t9"}}) + "\n")
            writer.write(json.dumps({"type": "status", "terminal": {"address": "t2"}}) + "\n")
            writer.flush()

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        try:
            with (
                mock.patch.object(herdr_backends, "run_cli", return_value={"spaces": spaces}),
                mock.patch.object(herdr_backends.subprocess, "Popen", return_value=proc),
            ):
                ok = backend.subscribe_events(["p-ceo", "p-watch"], on_event, stop)
        finally:
            writer.close()
            reader.close()
            t.join(timeout=2.0)

        self.assertTrue(ok)
        self.assertEqual(received, [{"type": "status", "terminal": {"address": "t2"}}])

    def test_permissions_json_and_controller_settings_include_herdr_app_and_hc_rules(self) -> None:
        perms_doc = json.loads(PERMISSIONS_JSON.read_text(encoding="utf-8"))
        expected_allow = {
            "command(hc ls)",
            "command(hc get)",
            "command(hc read)",
            "command(hc send)",
            "command(herdr-app ls)",
            "command(herdr-app status)",
        }
        expected_deny = {
            "command(hc server stop)",
            "command(hc server restart)",
            "command(hc kill)",
            "command(herdr-app do app.quit)",
            "command(herdr-app do window.close)",
        }

        for section in ("ceo", "lane"):
            self.assertTrue(expected_allow.issubset(set(perms_doc[section]["allow"])))
            self.assertTrue(expected_deny.issubset(set(perms_doc[section]["deny"])))
        self.assertTrue(
            {
                "command(factory-ctl notify)",
                "command(factory-ctl alert)",
            }.issubset(set(perms_doc["ceo"]["allow"]))
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ctl = FactoryController(
                ledger=FactoryLedger(db_path=tmp_path / "factory.db"),
                herdr=HerdrClient(dry_run=True, backend="app"),
                jev=FactoryJevRouter(),
                dry_run=True,
            )
            hq_dir = tmp_path / "hq"
            hq_dir.mkdir()
            wt_dir = tmp_path / "wt"
            wt_dir.mkdir()

            ceo_path = ctl._write_ceo_settings(hq_dir)
            lane_path = ctl._write_lane_settings(wt_dir, repo_name="dotfiles")

            ceo_settings = json.loads(ceo_path.read_text(encoding="utf-8"))
            lane_settings = json.loads(lane_path.read_text(encoding="utf-8"))

            for settings in (ceo_settings, lane_settings):
                allow_set = set(settings["permissions"]["allow"])
                deny_set = set(settings["permissions"]["deny"])
                self.assertTrue(expected_allow.issubset(allow_set))
                self.assertTrue(expected_deny.issubset(deny_set))
            self.assertIn("command(factory-ctl alert)", ceo_settings["permissions"]["allow"])

    def test_factory_ctl_notify_and_alert_cli_flows(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "factory.db"
            with (
                mock.patch.dict(os.environ, {"HERDR_APP_HOME": tmp, "XDG_STATE_HOME": tmp}, clear=False),
                mock.patch.object(herdr_backends.HerdrAppBackend, "workspace_list", return_value=[]),
            ):
                buf = io.StringIO()
                with mock.patch("sys.stdout", new=buf):
                    rc = ctl_mod.main(
                        ["--backend", "app", "--dry-run", "notify", "Dry", "--body", "Body", "--sound", "request"]
                    )
                self.assertEqual(rc, 0)
                self.assertFalse((Path(tmp) / "factory" / "state.db").exists())

                with mock.patch.object(
                    herdr_backends.HerdrAppBackend,
                    "notification_show",
                    return_value={"shown": True, "sound_played": True, "channels": {}},
                ):
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", new=buf):
                        rc = ctl_mod.main(
                            [
                                "--backend",
                                "app",
                                "--db",
                                str(db_path),
                                "notify",
                                "Need decision",
                                "--body",
                                "Choose option",
                                "--sound",
                                "request",
                            ]
                        )
                    self.assertEqual(rc, 0)
                    payload = json.loads(buf.getvalue())
                    self.assertTrue(payload["escalated"])
                    alert_id = payload["alert_id"]

                buf_list = io.StringIO()
                with mock.patch("sys.stdout", new=buf_list):
                    rc = ctl_mod.main(["--db", str(db_path), "alert", "list"])
                self.assertEqual(rc, 0)
                listed = json.loads(buf_list.getvalue())["alerts"]
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["alert_id"], alert_id)

                buf_ack = io.StringIO()
                with mock.patch("sys.stdout", new=buf_ack):
                    rc = ctl_mod.main(["--db", str(db_path), "alert", "ack", "--id", alert_id])
                self.assertEqual(rc, 0)
                acked = json.loads(buf_ack.getvalue())
                self.assertEqual(acked["resolved"], 1)

                buf_list2 = io.StringIO()
                with mock.patch("sys.stdout", new=buf_list2):
                    rc = ctl_mod.main(["--db", str(db_path), "alert", "list"])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf_list2.getvalue())["alerts"], [])

    def test_agent_list_skips_bare_shells_and_enriches_permission_blocked_details(self) -> None:
        backend = HerdrAppBackend(app_binary="herdr-app", hc_binary="hc")
        spaces = [
            {
                "id": "sp-lane",
                "name": "kube-lvl47-kube-e3kx",
                "active": False,
                "folder": "/tmp/wt-e3kx",
                "tabs": [
                    {
                        "id": "tab-lane",
                        "active": True,
                        "terminals": [
                            {"pane": "p-orch", "terminal": "t1p", "name": None, "app": "zsh", "status": None},
                            {"pane": "p-watch", "terminal": "t8", "name": "watch", "app": "bash", "status": "running"},
                            {
                                "pane": "p-brain",
                                "terminal": "t1q",
                                "name": "brain-kube-lvl47-kube-e3kx",
                                "app": "antigravity",
                                "status": "blocked",
                            },
                        ],
                    }
                ],
            }
        ]

        def fake_cli_head(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": spaces}
            if argv == ["hc", "get", "--json", "t1q"]:
                return {
                    "address": "t1q",
                    "status": {
                        "app": "antigravity",
                        "kind": "permission",
                        "msg": "Approve Bash: kubectl --context vas -n monitoring logs version-checker",
                        "state": "blocked",
                    },
                    "labels": {"factory.agent": "brain-kube-lvl47-kube-e3kx", "factory.kind": "agy"},
                }
            raise AssertionError(f"Unexpected argv: {argv}")

        with mock.patch.object(herdr_backends, "run_cli", side_effect=fake_cli_head):
            agents = backend.agent_list()

        self.assertEqual([a["pane_id"] for a in agents], ["p-brain"])
        self.assertEqual(agents[0]["status_kind"], "permission")
        self.assertIn("kubectl --context vas", agents[0]["status_msg"])

    def test_agent_list_filters_stale_bare_shells_and_preserves_fast_path(self) -> None:
        spaces = [
            {
                "id": "sp1",
                "name": "factory-hq",
                "active": True,
                "folder": "/tmp/hq",
                "tabs": [
                    {
                        "id": "tab1",
                        "active": True,
                        "terminals": [
                            {"pane": "p1", "terminal": "t1", "name": "ceo", "app": "antigravity", "status": "idle"},
                            {"pane": "p2", "terminal": "t2", "name": "build-1", "app": "antigravity", "status": None},
                            {"pane": "p3", "terminal": "t3", "name": "brain-1", "app": "agy", "status": None},
                            {"pane": "p4", "terminal": "t4", "name": "live-2", "app": "agy", "status": None},
                        ],
                    }
                ],
            }
        ]
        hc_calls: list[list[str]] = []

        def fake_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": spaces}
            hc_calls.append(argv)
            if argv == ["hc", "get", "--json", "t2"]:
                return {
                    "address": "t2",
                    "state": "live",
                    "status": None,
                    "foreground": {"name": "zsh", "pid": 2001},
                    "labels": {"factory.agent": "build-1", "factory.kind": "agy"},
                }
            if argv == ["hc", "get", "--json", "t3"]:
                return {
                    "address": "t3",
                    "state": "finished",
                    "status": None,
                    "foreground": None,
                }
            if argv == ["hc", "get", "--json", "t4"]:
                return {
                    "address": "t4",
                    "state": "live",
                    "status": None,
                    "foreground": {"name": "agy", "pid": 4004},
                    "labels": {"factory.agent": "live-2", "factory.kind": "agy"},
                }
            raise AssertionError(f"Unexpected argv: {argv}")

        backend = herdr_backends.HerdrAppBackend()
        with (
            mock.patch.object(herdr_backends, "run_cli", side_effect=fake_cli),
            mock.patch.object(herdr_backends, "discover_agy_session_for_pid", return_value="sess-4004"),
        ):
            agents = backend.agent_list()

        self.assertEqual([a["terminal_id"] for a in agents], ["t1", "t4"])
        self.assertNotIn(["hc", "get", "--json", "t1"], hc_calls)
        self.assertEqual(agents[1]["agent_session"], {"kind": "id", "value": "sess-4004"})

    def test_hc_ls_spaces_clears_app_kind_for_bare_shell(self) -> None:
        doc = {
            "spaces": [
                {
                    "id": "sp1",
                    "name": "lane-1",
                    "folder": "/tmp/lane",
                    "tabs": [
                        {
                            "id": "tab1",
                            "name": "1",
                            "root": {"type": "block", "id": "p1", "content": {"terminal": "t1"}},
                        }
                    ],
                }
            ]
        }
        ls_json = {
            "terminals": [
                {
                    "address": "t1",
                    "agent": "zsh",
                    "status": None,
                    "labels": {"factory.agent": "build-1", "factory.kind": "agy"},
                }
            ]
        }
        backend = herdr_backends.HerdrAppBackend()
        with (
            mock.patch.object(backend, "_hc_doc_get", return_value=(doc, 1)),
            mock.patch.object(backend, "_hc", return_value=ls_json),
        ):
            spaces = backend._hc_ls_spaces()
        term = spaces[0]["tabs"][0]["terminals"][0]
        self.assertIsNone(term["app"])
        self.assertIsNone(term["status"])

    def test_pane_is_shell_pane_set_label_and_agent_get_session(self) -> None:
        def fake_cli(argv: list[str], *, timeout: float | None = 30.0, parse_json: bool = True) -> Any:
            if argv == ["herdr-app", "ls"]:
                return {"spaces": _sample_spaces()}
            if argv == ["hc", "get", "--json", "t2"]:
                return {"address": "t2", "state": "live", "status": None, "foreground": {"name": "zsh", "pid": 11}}
            if argv == ["hc", "get", "--json", "t3"]:
                return {"address": "t3", "state": "live", "status": None, "foreground": None, "argv": ["/usr/bin/zsh"]}
            if argv == ["hc", "get", "--json", "t1"]:
                return {"address": "t1", "state": "live", "status": None, "foreground": None, "argv": ["agy"]}
            if argv == ["hc", "get", "--json", "t4"]:
                return {
                    "address": "t4",
                    "state": "live",
                    "status": {"app": "antigravity", "state": "working"},
                    "foreground": {"name": "agy", "pid": 9999},
                    "labels": {"factory.agent": "build-1", "factory.kind": "agy"},
                }
            if argv == ["hc", "label", "t4", "factory.session=sess-9999"]:
                return ""
            raise AssertionError(f"Unexpected argv: {argv}")

        backend = herdr_backends.HerdrAppBackend()
        with (
            mock.patch.object(herdr_backends, "run_cli", side_effect=fake_cli),
            mock.patch.object(herdr_backends, "discover_agy_session_for_pid", return_value="sess-9999"),
        ):
            self.assertTrue(backend.pane_is_shell("p2"))
            self.assertTrue(backend.pane_is_shell("p3"))
            self.assertFalse(backend.pane_is_shell("p1"))
            self.assertFalse(backend.pane_is_shell("p4"))
            self.assertTrue(backend.pane_set_label("p4", "factory.session", "sess-9999"))
            info = backend.agent_get("build-1")
        self.assertEqual(info["agent_session"], {"kind": "id", "value": "sess-9999"})
        self.assertEqual(info["labels"]["factory.agent"], "build-1")

    def test_resolve_terminal_filters_remote_and_dead_terminals(self) -> None:
        ls_result = {
            "terminals": [
                {"address": "bay-claw/t2f", "state": "live"},
                {"address": "t1", "state": "finished"},
                {"address": "t2", "state": "exited"},
                {"address": "t3", "state": "dead"},
                {"address": "t4", "state": "live"},
            ]
        }
        local_backend = herdr_backends.HerdrAppBackend()
        with (
            mock.patch.object(local_backend, "_flatten_panes", return_value=[]),
            mock.patch.object(local_backend, "_hc", return_value=ls_result),
        ):
            self.assertEqual(local_backend._resolve_terminal("ceo"), "t4")

        local_only_remote = herdr_backends.HerdrAppBackend()
        with (
            mock.patch.object(local_only_remote, "_flatten_panes", return_value=[]),
            mock.patch.object(
                local_only_remote,
                "_hc",
                return_value={"terminals": [{"address": "bay-claw/t2f", "state": "live"}]},
            ),
        ):
            self.assertEqual(local_only_remote._resolve_terminal("ceo"), "ceo")

        remote_backend = herdr_backends.HerdrAppBackend(machine="bay-claw")
        with (
            mock.patch.object(remote_backend, "_flatten_panes", return_value=[]),
            mock.patch.object(remote_backend, "_hc", return_value=ls_result),
        ):
            self.assertEqual(remote_backend._resolve_terminal("ceo"), "bay-claw/t2f")

    def test_stop_pane_agent_kills_foreground_agent_without_closing_shell(self) -> None:
        backend = herdr_backends.HerdrAppBackend()
        shell_states = iter([False, True])
        killed: list[tuple[int, int]] = []

        def fake_hc(args: list[str], **_kwargs):
            if args[:2] == ["get", "--json"]:
                return {
                    "address": "t59",
                    "pid": 1000,
                    "state": "live",
                    "foreground": {"pid": 2000, "name": "agy"},
                }
            raise AssertionError(f"unexpected hc call: {args}")

        with (
            mock.patch.object(backend, "_resolve_terminal", return_value="t59"),
            mock.patch.object(backend, "pane_is_shell", side_effect=lambda _p: next(shell_states, True)),
            mock.patch.object(backend, "_hc", side_effect=fake_hc),
            mock.patch.object(herdr_backends.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))),
            mock.patch.object(herdr_backends.time, "sleep", return_value=None),
        ):
            self.assertTrue(backend.stop_pane_agent("pane-pro", timeout_s=1.0))

        self.assertEqual(killed, [(2000, herdr_backends.signal.SIGTERM)])

    def test_agy_model_matches_label_and_extract_args(self) -> None:
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-helium-high", "Gemini Helium (High)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-helium-xhigh", "Gemini Helium (XHigh)"))
        self.assertFalse(herdr_backends.agy_model_matches_label("gemini-helium-high", "Gemini Neon (High)"))
        self.assertFalse(herdr_backends.agy_model_matches_label("gemini-helium-high", "Gemini Helium (XHigh)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-4-neon-high", "Gemini Neon (High)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-pro-orchestrator", "Orchestrator (Carbon)"))
        self.assertFalse(herdr_backends.agy_model_matches_label("gemini-pro-orchestrator", "Orchestrator (Neon)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"))
        self.assertTrue(herdr_backends.agy_model_matches_label("claude-opus-5-5-high", "Claude Opus 5.5 (High)"))
        self.assertFalse(herdr_backends.agy_model_matches_label("gemini-3-pro", "Gemini Neon (High)"))
        self.assertEqual(
            herdr_backends._extract_model_from_agy_args(["--mode", "auto", "--model", "gemini-helium-high"]),
            "gemini-helium-high",
        )
        self.assertEqual(
            herdr_backends._extract_model_from_agy_args(["--model=gemini-helium-xhigh", "--sandbox"]),
            "gemini-helium-xhigh",
        )
        self.assertIsNone(herdr_backends._extract_model_from_agy_args(["--mode", "auto"]))

    def test_agy_bootstrap_detects_model_mismatch_and_permanent_flag_failure(self) -> None:
        backend = herdr_backends.HerdrAppBackend()
        raw_idle = {
            "address": "t4",
            "pid": 1000,
            "foreground": {"name": "agy", "pid": os.getpid(), "argv": ["agy", "--model", "gemini-helium-high"]},
            "status": {"app": "antigravity", "state": "idle"},
            "state": "live",
        }
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli-20261222_101547.log"

            # 1) Wrong model propagated (Neon instead of Helium)
            log_path.write_text(
                "I1222 10:15:47.701 1 overrides.go:92] --mode: overriding agent mode to auto\n"
                'I1222 10:15:49.000 400 model_config_manager.go:504] Propagating selected model override to backend: label="Gemini Neon (High)"\n'
                "I1222 10:15:49.500 260 experiment_manager.go:118] Experiments refreshed after login\n"
                "I1222 10:15:49.600 260 admin_controls_manager.go:156] SetCycleMode called: auto\n",
                encoding="utf-8",
            )
            mismatch_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5])
            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(mismatch_clock, 2.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                st = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertFalse(st["ready"])
                self.assertTrue(st["model_mismatch"])
                self.assertEqual(st["propagated_model_label"], "Gemini Neon (High)")
                with self.assertRaisesRegex(HerdrError, r"agent_not_ready.*model mismatch.*gemini-helium-high.*Gemini Neon"):
                    backend._wait_for_agent_ready(
                        "build-1",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=1.0,
                        require_model=True,
                        expected_model="gemini-helium-high",
                    )

            # 2) Permanent post-auth model flag failure (2x model_config_manager.go:126, no propagation) fails fast
            log_path.write_text(
                "E1222 10:15:47.701 1 common.go:373] failed to apply model override: model gemini-helium-high is not recognized as a known model or custom model in settings\n"
                'W1222 10:15:57.720 758 cache.go:303] Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": net/http: TLS handshake timeout\n'
                "W1222 10:15:57.721 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: model gemini-helium-high is not recognized\n"
                "W1222 10:17:05.734 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: model gemini-helium-high is not recognized\n",
                encoding="utf-8",
            )
            perm_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0])
            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(perm_clock, 1.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                st_perm = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertFalse(st_perm["ready"])
                self.assertEqual(st_perm["model_flag_failed"], 2)
                self.assertTrue(st_perm["model_permanently_failed"])
                with self.assertRaisesRegex(HerdrError, r"agent_not_ready.*model flag permanently failed"):
                    backend._wait_for_agent_ready(
                        "build-1",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=20.0,
                        require_model=True,
                        expected_model="gemini-helium-high",
                    )

            # 3) Clean Helium match
            log_path.write_text(
                "I1222 10:18:00.823 447 model_config_manager.go:504] Propagating selected model override to backend: label=\"Gemini Helium (High)\"\n"
                "I1222 10:18:02.598 260 experiment_manager.go:118] Experiments refreshed after login\n"
                "I1222 10:18:02.600 260 admin_controls_manager.go:156] SetCycleMode called: auto\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=log_path),
            ):
                st_ok = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertTrue(st_ok["ready"])
                self.assertFalse(st_ok["model_mismatch"])
                self.assertFalse(st_ok["model_permanently_failed"])
                self.assertEqual(st_ok["propagated_model_label"], "Gemini Helium (High)")

    def test_agy_eligibility_eof_regex_and_bootstrap_status(self) -> None:
        wrapped_eof = (
            "> Load /home/linroot/dotfiles/factory/.config/factory/prompts/brain.md. Read\n"
            "    /home/linroot/.herdr/worktrees/demo/.factory/task.json\n"
            "    intake\n\n"
            "  ⚠ Eligibility Check\n"
            "    ⎿  Eligibility check failed: Post\n"
            '       "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n'
        )
        self.assertIsNotNone(herdr_backends.AGY_NETWORK_TIMEOUT_RE.search(wrapped_eof))
        self.assertIsNotNone(herdr_backends.AGY_ELIGIBILITY_ERROR_RE.search(wrapped_eof))
        self.assertEqual(
            herdr_backends.classify_agy_eligibility_error(wrapped_eof),
            "eligibility_network_error",
        )
        perm_err = (
            "  ⚠ Eligibility Check\n"
            "    ⎿  Eligibility check failed: Post\n"
            '       "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": FAILED_PRECONDITION\n'
        )
        self.assertEqual(
            herdr_backends.classify_agy_eligibility_error(perm_err),
            "eligibility_permanent",
        )
        self.assertIsNone(herdr_backends.classify_agy_eligibility_error("all checks passed"))

        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "cli-eof.log"
            log_path.write_text(
                'W1222 11:00:01.000 100 cache.go:303] Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n',
                encoding="utf-8",
            )
            st = herdr_backends._agy_log_bootstrap_status(log_path, require_model=True)
            self.assertFalse(st["ready"])
            self.assertEqual(st["network_timeouts"], 1)
            self.assertEqual(st["eligibility_errors"], 1)
            self.assertIn("loadCodeAssist", st["excerpt"])
            self.assertIn("EOF", st["excerpt"])

            perm_log = Path(td) / "cli-perm.log"
            perm_log.write_text(
                'W1222 11:00:02.000 100 cache.go:303] Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": FAILED_PRECONDITION\n',
                encoding="utf-8",
            )
            st_perm = herdr_backends._agy_log_bootstrap_status(perm_log, require_model=True)
            self.assertEqual(st_perm["eligibility_errors"], 1)
            self.assertEqual(st_perm["network_timeouts"], 0)

    def test_agy_bootstrap_network_induced_flag_and_excerpt_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_net = Path(td) / "cli-net-storm.log"
            play_spam = "\n".join(
                f'E1222 17:40:{i:02d}.180376 82 client.go:154] Post "https://play.googleapis.com/log": net/http: TLS handshake timeout'
                for i in range(40)
            )
            log_net.write_text(
                "W1222 17:38:01.000 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 17:38:02.000 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                'W1222 17:38:03.000 1302 cache.go:303] Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": net/http: TLS handshake timeout\n'
                f"{play_spam}\n",
                encoding="utf-8",
            )
            st_net = herdr_backends._agy_log_bootstrap_status(
                log_net,
                require_model=True,
                expected_model="gemini-helium-high",
            )
            self.assertFalse(st_net["ready"])
            self.assertTrue(st_net["model_permanently_failed"])
            self.assertTrue(st_net["model_flag_network_induced"])
            self.assertGreater(st_net["network_timeouts"], 0)
            self.assertLessEqual(len(st_net["excerpt"]), 500)
            self.assertIn("Failed to resolve model flag", st_net["excerpt"])
            self.assertIn("loadCodeAssist", st_net["excerpt"])
            self.assertNotIn("play.googleapis.com/log", st_net["excerpt"])

            log_clean_perm = Path(td) / "cli-clean-perm.log"
            log_clean_perm.write_text(
                "W1222 17:38:01.000 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 17:38:02.000 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n",
                encoding="utf-8",
            )
            st_clean_perm = herdr_backends._agy_log_bootstrap_status(log_clean_perm, require_model=True)
            self.assertTrue(st_clean_perm["model_permanently_failed"])
            self.assertFalse(st_clean_perm["model_flag_network_induced"])

            log_ok = Path(td) / "cli-ok-with-tls.log"
            log_ok.write_text(
                'I1222 17:38:01.000 1 model_config_manager.go:410] Propagating selected model override to backend: label="Gemini Helium (High)"\n'
                "I1222 17:38:02.000 1 experiment_manager.go:118] Experiments refreshed after login\n"
                "W1222 17:38:03.000 759 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                "W1222 17:38:04.000 938 model_config_manager.go:126] Failed to resolve model flag gemini-helium-high: unknown\n"
                'W1222 17:38:05.000 82 client.go:154] Post "https://play.googleapis.com/log": net/http: TLS handshake timeout\n',
                encoding="utf-8",
            )
            st_ok = herdr_backends._agy_log_bootstrap_status(log_ok, require_model=True)
            self.assertFalse(st_ok["model_permanently_failed"])
            self.assertFalse(st_ok["model_flag_network_induced"])
            self.assertIn("play.googleapis.com/log", st_ok["excerpt"])

            log_play_only = Path(td) / "cli-play-only.log"
            log_play_only.write_text(
                'E1222 17:40:13.180376 82 client.go:154] Post "https://play.googleapis.com/log": net/http: TLS handshake timeout\n',
                encoding="utf-8",
            )
            st_play = herdr_backends._agy_log_bootstrap_status(log_play_only, require_model=True)
            self.assertIn("play.googleapis.com/log", st_play["excerpt"])

            base_st = herdr_backends.HerdrBackend.agy_bootstrap_status(object(), "p1")
            self.assertEqual(base_st["eligibility_errors"], 0)
            self.assertFalse(base_st["model_flag_network_induced"])
            self.assertFalse(base_st["shared_log"])

    def test_agy_log_file_resolution_and_shared_log_detection(self) -> None:
        self.assertEqual(
            herdr_backends._extract_log_file_from_agy_args(["agy", "--log-file", "/tmp/a.log", "--mode", "auto"]),
            Path("/tmp/a.log"),
        )
        self.assertEqual(
            herdr_backends._extract_log_file_from_agy_args(["agy", "--log-file=/tmp/b.log"]),
            Path("/tmp/b.log"),
        )
        self.assertEqual(
            herdr_backends._extract_log_file_from_agy_args(
                ["agy", "--log-file", "/tmp/first.log", "--log-file=/tmp/last.log"]
            ),
            Path("/tmp/last.log"),
        )
        self.assertEqual(
            herdr_backends._extract_log_file_from_agy_args(
                ["agy", "--log-file", "/tmp/real.log", "--", "--log-file", "/tmp/ignored.log"]
            ),
            Path("/tmp/real.log"),
        )
        self.assertIsNone(herdr_backends._extract_log_file_from_agy_args(["agy", "--mode", "auto"]))
        self.assertIsNone(herdr_backends._extract_log_file_from_agy_args(["agy", "--log-file", "  "]))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_root = root / "proc"
            custom_log = root / "custom-pane.log"
            custom_log.write_text("ok\n", encoding="utf-8")
            cli_log = root / "cli-20261223_074132.log"
            cli_log.write_text("ok\n", encoding="utf-8")
            other_log = root / "cli-20261223_074199.log"
            other_log.write_text("ok\n", encoding="utf-8")

            def make_proc(
                pid: int,
                *,
                comm: str,
                ppid: int,
                fd1: Path | None = None,
                fd2: Path | None = None,
                cmdline: list[str] | None = None,
            ) -> None:
                pdir = proc_root / str(pid)
                (pdir / "fd").mkdir(parents=True, exist_ok=True)
                (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
                (pdir / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0\n", encoding="utf-8")
                if fd1 is not None:
                    os.symlink(str(fd1), str(pdir / "fd" / "1"))
                if fd2 is not None:
                    os.symlink(str(fd2), str(pdir / "fd" / "2"))
                if cmdline is not None:
                    (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")

            make_proc(1001, comm="agy", ppid=500, fd1=cli_log, cmdline=["agy", "--log-file", str(custom_log)])
            self.assertEqual(
                herdr_backends._resolve_agy_cli_log_path(
                    1001,
                    argv=["agy", "--log-file", str(custom_log)],
                    proc_root=proc_root,
                ),
                custom_log,
            )
            self.assertEqual(
                herdr_backends._resolve_agy_cli_log_path(1001, argv=["agy", "--mode", "auto"], proc_root=proc_root),
                cli_log,
            )
            make_proc(1002, comm="agy", ppid=500, cmdline=["agy", f"--log-file={custom_log}"])
            self.assertEqual(
                herdr_backends._resolve_agy_cli_log_path(1002, proc_root=proc_root),
                custom_log,
            )

            self.assertFalse(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))
            make_proc(1003, comm="agy", ppid=501, fd1=other_log)
            self.assertFalse(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))
            make_proc(1004, comm="python3", ppid=502, fd1=cli_log)
            self.assertFalse(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))
            make_proc(1005, comm="agy", ppid=1001, fd1=cli_log)
            self.assertFalse(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))
            make_proc(500, comm="agy", ppid=1, fd1=cli_log)
            self.assertFalse(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))
            make_proc(2002, comm="agy", ppid=900, fd2=cli_log)
            self.assertTrue(herdr_backends._is_agy_log_shared_in_proc(cli_log, 1001, proc_root=proc_root))

    def test_agy_bootstrap_shared_log_fails_open_without_false_model_mismatch(self) -> None:
        backend = herdr_backends.HerdrAppBackend()
        own_pid = os.getpid()
        raw_idle = {
            "address": "t4",
            "pid": 1000,
            "foreground": {
                "name": "agy",
                "pid": own_pid,
                "argv": ["agy", "--model", "gemini-helium-high"],
            },
            "status": {"app": "antigravity", "state": "idle"},
            "state": "live",
        }
        with tempfile.TemporaryDirectory() as tmp:
            shared_log = Path(tmp) / "cli-20261223_074132.log"
            shared_log.write_text(
                f"I1223 07:41:32.100 1 server.go:100] Starting language server process with pid {own_pid}\n"
                "I1223 07:41:32.200 1 server.go:100] Starting language server process with pid 999999\n"
                'I1223 07:41:43.095 1052 model_config_manager.go:504] Propagating selected model override to backend: label="Gemini Neon (High)"\n'
                "I1223 07:41:43.200 260 experiment_manager.go:118] Experiments refreshed after login\n",
                encoding="utf-8",
            )
            st_multi = herdr_backends._agy_log_bootstrap_status(
                shared_log,
                require_model=True,
                expected_model="gemini-helium-high",
                expected_pid=own_pid,
            )
            self.assertTrue(st_multi["shared_log"])
            self.assertTrue(st_multi["ready"])
            self.assertFalse(st_multi["log_readable"])
            self.assertFalse(st_multi["model_mismatch"])
            self.assertIsNone(st_multi["propagated_model_label"])

            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=shared_log),
                mock.patch.object(herdr_backends, "_is_agy_log_shared_in_proc", return_value=False),
            ):
                st_backend = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertTrue(st_backend["shared_log"])
                self.assertTrue(st_backend["ready"])
                self.assertFalse(st_backend["model_mismatch"])
                self.assertIsNone(st_backend["propagated_model_label"])
                backend._wait_for_agent_ready(
                    "build-1",
                    "t4",
                    30000,
                    agent_kind="agy",
                    experiment_timeout_s=1.0,
                    require_model=True,
                    expected_model="gemini-helium-high",
                )

            foreign_log = Path(tmp) / "cli-foreign.log"
            foreign_log.write_text(
                "I1223 07:41:32.200 1 server.go:100] Starting language server process with pid 2002\n"
                'I1223 07:41:43.095 1052 model_config_manager.go:504] Propagating selected model override to backend: label="Gemini Neon (High)"\n',
                encoding="utf-8",
            )
            st_foreign = herdr_backends._agy_log_bootstrap_status(
                foreign_log,
                require_model=True,
                expected_model="gemini-helium-high",
                expected_pid=1001,
            )
            self.assertTrue(st_foreign["shared_log"])
            self.assertTrue(st_foreign["ready"])
            self.assertFalse(st_foreign["model_mismatch"])

            own_mismatch_log = Path(tmp) / "cli-own-mismatch.log"
            own_mismatch_log.write_text(
                f"I1223 07:41:32.100 1 server.go:100] Starting language server process with pid {own_pid}\n"
                'I1223 07:41:43.095 1052 model_config_manager.go:504] Propagating selected model override to backend: label="Gemini Neon (High)"\n'
                "I1223 07:41:43.200 260 experiment_manager.go:118] Experiments refreshed after login\n",
                encoding="utf-8",
            )
            mismatch_clock = iter([0.0, 0.0, 0.0, 0.5, 1.0, 1.5])
            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=own_mismatch_log),
                mock.patch.object(herdr_backends, "_is_agy_log_shared_in_proc", return_value=False),
                mock.patch.object(herdr_backends.time, "monotonic", side_effect=lambda: next(mismatch_clock, 2.0)),
                mock.patch.object(herdr_backends.time, "sleep", return_value=None),
            ):
                st_real = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertFalse(st_real["shared_log"])
                self.assertFalse(st_real["ready"])
                self.assertTrue(st_real["model_mismatch"])
                with self.assertRaisesRegex(HerdrError, r"agent_not_ready.*model mismatch.*gemini-helium-high.*Gemini Neon"):
                    backend._wait_for_agent_ready(
                        "build-1",
                        "t4",
                        30000,
                        agent_kind="agy",
                        experiment_timeout_s=1.0,
                        require_model=True,
                        expected_model="gemini-helium-high",
                    )

            with (
                mock.patch.object(backend, "_resolve_terminal", return_value="t4"),
                mock.patch.object(backend, "_hc", return_value={"ok": True, "result": raw_idle}),
                mock.patch.object(herdr_backends, "_resolve_agy_cli_log_path", return_value=own_mismatch_log),
                mock.patch.object(herdr_backends, "_is_agy_log_shared_in_proc", return_value=True),
            ):
                st_hint = backend.agy_bootstrap_status("t4", require_model=True, expected_model="gemini-helium-high")
                self.assertTrue(st_hint["shared_log"])
                self.assertTrue(st_hint["ready"])
                self.assertFalse(st_hint["model_mismatch"])


if __name__ == "__main__":
    unittest.main()
