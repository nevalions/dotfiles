#!/usr/bin/env python3
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "agy" / ".gemini" / "config" / "plugins" / "honcho"
MCP_CONFIG_PATH = PLUGIN_DIR / "mcp_config.json"
MCP_SERVER_PATH = PLUGIN_DIR / "mcp_server.py"


def load_server_module():
    """Load the honcho mcp_server module directly from the plugin path."""
    spec = importlib.util.spec_from_file_location("honcho_mcp_server", MCP_SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeHTTPResponse:
    """Minimal urllib response context manager returning JSON bytes."""

    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestAgyHonchoMcp(unittest.TestCase):
    """Unit tests for the honcho AGY MCP plugin server and config."""

    def setUp(self):
        self.mod = load_server_module()

    def test_mcp_config_is_secret_free_and_valid(self):
        data = json.loads(MCP_CONFIG_PATH.read_text(encoding="utf-8"))
        srv = data["mcpServers"]["honcho"]
        self.assertEqual(srv["command"], "python3")
        env = srv["env"]
        self.assertNotIn("HONCHO_API_KEY", env)
        raw = MCP_CONFIG_PATH.read_text(encoding="utf-8")
        self.assertNotIn("eyJ", raw)
        self.assertNotIn("Bearer ", raw)
        self.assertEqual(env["HONCHO_BASE_URL"], "http://100.64.0.16:18000")
        self.assertEqual(env["HONCHO_WORKSPACE_ID"], "hermes-personal")

    def test_jsonrpc_lifecycle(self):
        init_resp = self.mod.handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "honcho")

        ping_resp = self.mod.handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp["result"], {})

        notif = self.mod.handle_rpc_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif)

        tools_resp = self.mod.handle_rpc_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "honcho_profile",
                "honcho_context",
                "honcho_search",
                "honcho_reasoning",
                "honcho_conclude",
            ],
        )

    def test_missing_api_key_returns_mcp_error(self):
        with (
            mock.patch.dict(os.environ, {"HONCHO_API_KEY": ""}, clear=False),
            mock.patch.object(self.mod, "ENV_FILES", ()),
            mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", Path("/nonexistent/honcho.json")),
            mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
        ):
            resp = self.mod.handle_rpc_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "honcho_profile", "arguments": {}},
                }
            )
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("HONCHO_API_KEY", resp["result"]["content"][0]["text"])

    def test_env_file_permissions_and_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_env = root / "good.env"
            good_env.write_text("HONCHO_API_KEY=tok-good\n", encoding="utf-8")
            os.chmod(good_env, 0o600)

            bad_env = root / "bad.env"
            bad_env.write_text("HONCHO_API_KEY=tok-bad\n", encoding="utf-8")
            os.chmod(bad_env, 0o644)

            sym_env = root / "sym.env"
            sym_env.symlink_to(good_env)

            with (
                mock.patch.dict(os.environ, {"HONCHO_API_KEY": ""}, clear=False),
                mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", root / "missing.json"),
                mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
            ):
                with mock.patch.object(self.mod, "ENV_FILES", (bad_env, sym_env)):
                    self.assertEqual(self.mod.resolve_settings()["api_key"], "")

                with mock.patch.object(self.mod, "ENV_FILES", (bad_env, good_env)):
                    self.assertEqual(self.mod.resolve_settings()["api_key"], "tok-good")

    def test_honcho_config_json_fallback_and_env_expansion(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "baseUrl": "http://100.64.0.16:18000",
                        "hosts": {"agy": {"apiKey": "${MY_TEST_KEY}"}},
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {"HONCHO_API_KEY": "<YOUR_API_KEY>", "MY_TEST_KEY": "tok-from-cfg"},
                    clear=False,
                ),
                mock.patch.object(self.mod, "ENV_FILES", ()),
                mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", cfg),
                mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
            ):
                resolved = self.mod.resolve_settings()
                self.assertEqual(resolved["api_key"], "tok-from-cfg")

    def test_rbw_locked_vs_unlocked(self):
        with (
            mock.patch.object(self.mod.shutil, "which", return_value="/usr/bin/rbw"),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["rbw", "unlocked"], 1, stdout="", stderr=""),
            ) as run_mock,
        ):
            self.assertIsNone(self.mod._rbw_api_key())
            self.assertEqual(run_mock.call_count, 1)

        with (
            mock.patch.object(self.mod.shutil, "which", return_value="/usr/bin/rbw"),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(["rbw", "unlocked"], 0, stdout="", stderr=""),
                    subprocess.CompletedProcess(["rbw", "get", "Honcho Codex"], 0, stdout="tok-rbw\n", stderr=""),
                ],
            ) as run_mock,
        ):
            self.assertEqual(self.mod._rbw_api_key(), "tok-rbw")
            self.assertEqual(run_mock.call_count, 2)

    def test_proxy_bypass_for_tailnet_and_private_ips(self):
        self.assertTrue(self.mod._should_bypass_proxy("http://100.64.0.16:18000/v3/workspaces"))
        self.assertTrue(self.mod._should_bypass_proxy("http://127.0.0.1:8080"))
        self.assertTrue(self.mod._should_bypass_proxy("http://localhost:8080"))
        self.assertTrue(self.mod._should_bypass_proxy("http://192.168.1.50:18000"))
        self.assertFalse(self.mod._should_bypass_proxy("https://api.honcho.dev/v3/workspaces"))

        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = FakeHTTPResponse({"ok": True})
        with (
            mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1087"}, clear=False),
            mock.patch.object(urllib.request, "build_opener", return_value=fake_opener) as build_mock,
            mock.patch.object(urllib.request, "urlopen") as urlopen_mock,
        ):
            res = self.mod._http_json("GET", "http://100.64.0.16:18000/v3/workspaces", "tok-123")
            self.assertEqual(res, {"ok": True})
            build_mock.assert_called_once()
            proxy_handler = build_mock.call_args[0][0]
            self.assertIsInstance(proxy_handler, urllib.request.ProxyHandler)
            self.assertEqual(proxy_handler.proxies, {})
            urlopen_mock.assert_not_called()

    def test_all_five_tools_http_payloads(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, api_key, body))
            return {"method": method, "url": url, "body": body}

        with (
            mock.patch.dict(
                os.environ,
                {
                    "HONCHO_API_KEY": "tok-test",
                    "HONCHO_BASE_URL": "http://100.64.0.16:18000",
                    "HONCHO_WORKSPACE_ID": "hermes-personal",
                    "HONCHO_PEER_ID": "linroot",
                    "HONCHO_AI_PEER_ID": "antigravity",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            self.mod.handle_tool_call("honcho_profile", {"peer": "dotfiles"})
            self.mod.handle_tool_call("honcho_profile", {"peer": "dotfiles", "card": ["fact 1"]})
            self.mod.handle_tool_call(
                "honcho_context",
                {"peer": "linroot", "search_query": "kube", "max_conclusions": 5},
            )
            self.mod.handle_tool_call("honcho_search", {"query": "tailnet", "limit": 7})
            self.mod.handle_tool_call(
                "honcho_reasoning",
                {"query": "what changed?", "reasoning_level": "medium", "include_evidence": True},
            )
            self.mod.handle_tool_call("honcho_conclude", {"peer": "dotfiles", "conclusion": "uses stow"})
            self.mod.handle_tool_call("honcho_conclude", {"peer": "dotfiles", "list": True, "page": 2, "size": 10})
            self.mod.handle_tool_call("honcho_conclude", {"delete_id": "conc-123"})

        self.assertEqual(calls[0][0:2], ("GET", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/dotfiles/card"))
        self.assertEqual(calls[1][0:2], ("PUT", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/dotfiles/card"))
        self.assertEqual(calls[1][3], {"peer_card": ["fact 1"]})
        self.assertEqual(calls[2][0], "GET")
        self.assertIn("/peers/linroot/context?", calls[2][1])
        self.assertIn("search_query=kube", calls[2][1])
        self.assertIn("max_conclusions=5", calls[2][1])
        self.assertEqual(calls[3][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/linroot/search"))
        self.assertEqual(calls[3][3], {"query": "tailnet", "limit": 7})
        self.assertEqual(calls[4][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/linroot/chat"))
        self.assertEqual(
            calls[4][3],
            {"query": "what changed?", "stream": False, "reasoning_level": "medium", "include_evidence": True},
        )
        self.assertEqual(calls[5][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers"))
        self.assertEqual(calls[5][3], {"id": "antigravity"})
        self.assertEqual(calls[6][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers"))
        self.assertEqual(calls[6][3], {"id": "dotfiles"})
        self.assertEqual(calls[7][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions"))
        self.assertEqual(
            calls[7][3],
            {"conclusions": [{"content": "uses stow", "observer_id": "antigravity", "observed_id": "dotfiles"}]},
        )
        self.assertEqual(calls[8][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions/list?page=2&size=10"))
        self.assertEqual(calls[8][3], {"filters": {"observed_id": "dotfiles"}})
        self.assertEqual(calls[9][0:2], ("DELETE", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions/conc-123"))

    def test_peer_alias_resolution(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            return {"ok": True}

        with (
            mock.patch.dict(
                os.environ,
                {
                    "HONCHO_API_KEY": "tok-test",
                    "HONCHO_BASE_URL": "http://100.64.0.16:18000",
                    "HONCHO_WORKSPACE_ID": "hermes-personal",
                    "HONCHO_PEER_ID": "linroot",
                    "HONCHO_AI_PEER_ID": "antigravity",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            self.mod.handle_tool_call("honcho_profile", {"peer": "user", "target": "ai"})
            self.mod.handle_tool_call("honcho_context", {"peer": "ai"})
            self.mod.handle_tool_call("honcho_conclude", {"peer": "user", "observer": "ai", "list": True})

        self.assertEqual(
            calls[0],
            ("GET", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/linroot/card?target=antigravity", None),
        )
        self.assertEqual(
            calls[1],
            ("GET", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/antigravity/context", None),
        )
        self.assertEqual(
            calls[2],
            (
                "POST",
                "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions/list",
                {"filters": {"observed_id": "linroot"}},
            ),
        )


if __name__ == "__main__":
    unittest.main()
