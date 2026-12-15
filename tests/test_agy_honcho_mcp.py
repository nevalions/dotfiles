#!/usr/bin/env python3
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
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

    def read(self, size=-1):
        return self._raw if size < 0 else self._raw[:size]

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
            os.chmod(cfg, 0o600)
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
            mock.patch.dict(os.environ, {"RBW_TTY": "/dev/pts/42"}, clear=False),
            mock.patch.object(self.mod.shutil, "which", return_value="/usr/bin/rbw"),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["rbw", "unlocked"], 1, stdout="", stderr=""),
            ) as run_mock,
        ):
            self.assertIsNone(self.mod._rbw_api_key())
            self.assertEqual(run_mock.call_count, 1)
            kwargs = run_mock.call_args.kwargs
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertNotIn("RBW_TTY", kwargs["env"])
            self.assertLessEqual(kwargs["timeout"], 10)

        with (
            mock.patch.dict(os.environ, {"RBW_TTY": "/dev/pts/42"}, clear=False),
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
            for call in run_mock.call_args_list:
                self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                self.assertNotIn("RBW_TTY", call.kwargs["env"])
                self.assertLessEqual(call.kwargs["timeout"], 10)
            self.assertTrue(run_mock.call_args_list[1].kwargs["capture_output"])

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

        self.assertEqual(calls[0][0:2], ("GET", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/dotfiles/card"))
        self.assertEqual(calls[1][0], "GET")
        self.assertIn("/peers/linroot/context?", calls[1][1])
        self.assertIn("search_query=kube", calls[1][1])
        self.assertIn("max_conclusions=5", calls[1][1])
        self.assertEqual(calls[2][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/linroot/search"))
        self.assertEqual(calls[2][3], {"query": "tailnet", "limit": 7})
        self.assertEqual(calls[3][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/linroot/chat"))
        self.assertEqual(
            calls[3][3],
            {"query": "what changed?", "stream": False, "reasoning_level": "medium", "include_evidence": True},
        )
        self.assertEqual(calls[4][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions"))
        self.assertEqual(
            calls[4][3],
            {"conclusions": [{"content": "uses stow", "observer_id": "antigravity", "observed_id": "dotfiles"}]},
        )
        self.assertEqual(calls[5][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions/list?page=2&size=10"))
        self.assertEqual(calls[5][3], {"filters": {"observed_id": "dotfiles"}})

        self.assertFalse(
            any(m == "POST" and u == "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers" for m, u, _, _ in calls)
        )

    def test_delete_and_card_put_gated_off_by_default(self):
        with (
            mock.patch.dict(
                os.environ,
                {
                    "HONCHO_API_KEY": "tok-test",
                    "HONCHO_BASE_URL": "http://100.64.0.16:18000",
                    "HONCHO_WORKSPACE_ID": "hermes-personal",
                    "HONCHO_PEER_ID": "linroot",
                    "HONCHO_AI_PEER_ID": "antigravity",
                    "HONCHO_ENABLE_DELETE": "",
                    "HONCHO_ENABLE_CARD_PUT": "",
                    "HONCHO_ALLOWED_PEERS": "",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_profile", {"peer": "dotfiles", "card": ["fact 1"]})
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_conclude", {"delete_id": "conc-123"})
            http_mock.assert_not_called()

    def test_no_destructive_properties_in_tools_list_by_default(self):
        with mock.patch.dict(os.environ, {"HONCHO_ENABLE_DELETE": "", "HONCHO_ENABLE_CARD_PUT": ""}, clear=False):
            tools_resp = self.mod.handle_rpc_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertNotIn("delete_id", tools["honcho_conclude"]["inputSchema"]["properties"])
        self.assertNotIn("card", tools["honcho_profile"]["inputSchema"]["properties"])

    def test_destructive_tools_enabled_via_env(self):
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
                    "HONCHO_ENABLE_DELETE": "1",
                    "HONCHO_ENABLE_CARD_PUT": "1",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            tools_resp = self.mod.handle_rpc_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
            self.assertIn("delete_id", tools["honcho_conclude"]["inputSchema"]["properties"])
            self.assertIn("card", tools["honcho_profile"]["inputSchema"]["properties"])

            self.mod.handle_tool_call("honcho_profile", {"peer": "dotfiles", "card": ["fact 1"]})
            self.mod.handle_tool_call("honcho_conclude", {"delete_id": "conc-123"})

        self.assertEqual(calls[0][0:2], ("PUT", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/dotfiles/card"))
        self.assertEqual(calls[0][2], {"peer_card": ["fact 1"]})
        self.assertEqual(calls[1][0:2], ("DELETE", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions/conc-123"))

    def test_peer_restricted_to_grant(self):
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
                    "HONCHO_ALLOWED_PEERS": "dotfiles,antigravity",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            self.mod.handle_tool_call("honcho_context", {"peer": "dotfiles"})
            self.mod.handle_tool_call("honcho_conclude", {"peer": "dotfiles", "observer": "antigravity", "conclusion": "ok"})

            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_context", {"peer": "linroot"})
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_conclude", {"peer": "dotfiles", "observer": "intruder", "conclusion": "x"})

        self.assertEqual(len(calls), 2)

    def test_no_peer_auto_provisioning(self):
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
            self.mod.handle_tool_call("honcho_conclude", {"peer": "dotfiles", "conclusion": "uses stow"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0:2], ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions"))
        self.assertEqual(
            calls[0][2],
            {"conclusions": [{"content": "uses stow", "observer_id": "antigravity", "observed_id": "dotfiles"}]},
        )

    def test_honcho_config_owner_and_mode_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"apiKey": "tok-secret"}), encoding="utf-8")
            os.chmod(cfg, 0o644)
            with (
                mock.patch.dict(os.environ, {"HONCHO_API_KEY": ""}, clear=False),
                mock.patch.object(self.mod, "ENV_FILES", ()),
                mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", cfg),
                mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
            ):
                self.assertEqual(self.mod.resolve_settings()["api_key"], "")

            os.chmod(cfg, 0o600)
            with (
                mock.patch.dict(os.environ, {"HONCHO_API_KEY": ""}, clear=False),
                mock.patch.object(self.mod, "ENV_FILES", ()),
                mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", cfg),
                mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
            ):
                self.assertEqual(self.mod.resolve_settings()["api_key"], "tok-secret")

    def test_base_url_allowlist(self):
        allowed = [
            "https://api.honcho.dev",
            "http://localhost:18000",
            "http://127.0.0.1:18000",
            "http://[::1]:18000",
            "http://100.64.0.16:18000",
        ]
        for url in allowed:
            self.mod._validate_base_url(url)

        denied = [
            "",
            "http://api.honcho.dev",
            "http://100.64.0.17:18000",
            "http://evil.example.com",
            "https://user:pass@api.honcho.dev",
            "https://api.honcho.dev/path?query=1",
            "https://api.honcho.dev/#frag",
        ]
        for url in denied:
            with self.assertRaises(RuntimeError, msg=url):
                self.mod._validate_base_url(url)

    def test_base_url_allowlist_enforced_on_tool_call(self):
        with (
            mock.patch.dict(
                os.environ,
                {
                    "HONCHO_API_KEY": "tok-test",
                    "HONCHO_BASE_URL": "http://evil.example.com",
                },
                clear=False,
            ),
            mock.patch.object(self.mod, "ENV_FILES", ()),
            mock.patch.object(self.mod, "HONCHO_CONFIG_PATH", Path("/nonexistent/honcho.json")),
            mock.patch.object(self.mod, "_rbw_api_key", return_value=None),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_profile", {})
            http_mock.assert_not_called()

    def test_response_read_is_capped_at_1mib(self):
        class OversizedResponse:
            def read(self, size=-1):
                return b"x" * (size if size >= 0 else self.limit + 1)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        response = OversizedResponse()
        response.limit = self.mod.RESPONSE_LIMIT
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = response
        with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod._http_json("GET", "http://100.64.0.16:18000/v3/workspaces", "tok-123")
        self.assertIn("1 MiB", str(ctx.exception))

    def test_response_read_is_capped_at_1mib_utf8_boundary(self):
        payload_bytes = ("é" * (self.mod.RESPONSE_LIMIT // 2 + 10)).encode("utf-8")

        class Utf8OversizedResponse:
            def read(self, size=-1):
                return payload_bytes[:size] if size >= 0 else payload_bytes

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = Utf8OversizedResponse()
        with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod._http_json("GET", "https://api.honcho.dev/v3/workspaces", "tok-123")
        self.assertIn("1 MiB", str(ctx.exception))

    def test_http_error_details_are_sanitized(self):
        body = json.dumps(
            {
                "detail": [
                    {
                        "loc": ["body", "conclusions", 0],
                        "type": "value_error",
                        "msg": "Content exceeds maximum embedding token limit of 2000 (got 5000 tokens)",
                    },
                    {"loc": ["leak"], "type": "value_error", "msg": "secret-abc-123"},
                ]
            }
        ).encode("utf-8")
        err = urllib.error.HTTPError(
            "https://api.honcho.dev", 422, "Unprocessable Entity", {}, io.BytesIO(body)
        )
        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = err
        with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod._http_json("GET", "https://api.honcho.dev/v3/workspaces", "tok-123")
        text = str(ctx.exception)
        self.assertIn("HTTP 422", text)
        self.assertIn("embedding token limit 2000, actual 5000 tokens", text)
        self.assertNotIn("secret-abc-123", text)
        self.assertNotIn("leak", text)

    def test_http_error_non_validation_is_generic(self):
        err = urllib.error.HTTPError(
            "https://api.honcho.dev", 500, "Internal Server Error", {},
            io.BytesIO(b"stacktrace secret-token-xyz"),
        )
        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = err
        with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
            with self.assertRaises(RuntimeError) as ctx:
                self.mod._http_json("GET", "https://api.honcho.dev/v3/workspaces", "tok-123")
        text = str(ctx.exception)
        self.assertIn("HTTP 500", text)
        self.assertNotIn("secret-token-xyz", text)
        self.assertNotIn("stacktrace", text)

    def test_path_traversal_peer_rejected(self):
        with mock.patch.dict(os.environ, {"HONCHO_API_KEY": "tok-test", "HONCHO_ALLOWED_PEERS": ""}, clear=False):
            with self.assertRaises(ValueError):
                self.mod.handle_tool_call("honcho_profile", {"peer": ".."})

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

    def _base_env(self, **overrides):
        env = {
            "HONCHO_API_KEY": "tok-test",
            "HONCHO_BASE_URL": "http://100.64.0.16:18000",
            "HONCHO_WORKSPACE_ID": "hermes-personal",
            "HONCHO_PEER_ID": "linroot",
            "HONCHO_AI_PEER_ID": "antigravity",
            "HONCHO_ALLOWED_PEERS": "",
            "HONCHO_AUTO_PROVISION_PEERS": "1",
            "HONCHO_ENABLE_CARD_PUT": "",
            "HONCHO_ENABLE_DELETE": "",
        }
        env.update(overrides)
        return env

    def test_conclude_lazy_404_provisions_and_deduplicates_peers(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            if method == "POST" and url.endswith("/conclusions") and len(calls) == 1:
                raise self.mod._HonchoHTTPError(404, "Honcho request denied or failed (HTTP 404)")
            return {"ok": True, "created": True}

        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            res = self.mod.handle_tool_call(
                "honcho_conclude",
                {"peer": "government-tenders", "conclusion": "verified OKPD2"},
            )
            self.assertEqual(res, {"ok": True, "created": True})

            calls_same = []

            def fake_http_same(method, url, api_key, body=None, timeout=30.0):
                calls_same.append((method, url, body))
                if method == "POST" and url.endswith("/conclusions") and len(calls_same) == 1:
                    raise self.mod._HonchoHTTPError(404, "HTTP 404")
                return {"ok": True}

            with mock.patch.object(self.mod, "_http_json", side_effect=fake_http_same):
                self.mod.handle_tool_call(
                    "honcho_conclude",
                    {"peer": "antigravity", "observer": "antigravity", "conclusion": "self note"},
                )

        self.assertEqual(
            calls,
            [
                (
                    "POST",
                    "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions",
                    {"conclusions": [{"content": "verified OKPD2", "observer_id": "antigravity", "observed_id": "government-tenders"}]},
                ),
                (
                    "POST",
                    "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers",
                    {"id": "antigravity"},
                ),
                (
                    "POST",
                    "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers",
                    {"id": "government-tenders"},
                ),
                (
                    "POST",
                    "http://100.64.0.16:18000/v3/workspaces/hermes-personal/conclusions",
                    {"conclusions": [{"content": "verified OKPD2", "observer_id": "antigravity", "observed_id": "government-tenders"}]},
                ),
            ],
        )
        self.assertEqual(len(calls_same), 3)
        self.assertEqual(
            [c[2] for c in calls_same if c[1].endswith("/peers")],
            [{"id": "antigravity"}],
        )

    def test_conclude_404_end_to_end_urllib_retry(self):
        requests_seen = []

        def fake_open(req, timeout=30.0):
            requests_seen.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
            if req.full_url.endswith("/conclusions") and len(requests_seen) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"detail":"Peer not found"}')
                )
            return FakeHTTPResponse({"id": "conc-1"})

        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = fake_open
        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(urllib.request, "build_opener", return_value=fake_opener),
        ):
            res = self.mod.handle_tool_call(
                "honcho_conclude",
                {"peer": "government-tenders", "conclusion": "hydrated"},
            )
        self.assertEqual(res, {"id": "conc-1"})
        self.assertEqual(len(requests_seen), 4)
        self.assertEqual(requests_seen[1][1], "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers")
        self.assertEqual(requests_seen[2][1], "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers")

    def test_ensure_peer_ignores_409_conflict(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            if method == "POST" and url.endswith("/conclusions") and len(calls) == 1:
                raise self.mod._HonchoHTTPError(404, "HTTP 404")
            if method == "POST" and url.endswith("/peers") and body == {"id": "antigravity"}:
                raise self.mod._HonchoHTTPError(409, "HTTP 409")
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            res = self.mod.handle_tool_call(
                "honcho_conclude",
                {"peer": "government-tenders", "conclusion": "ok"},
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(calls), 4)

    def test_conclude_404_retries_at_most_once(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            if method == "POST" and url.endswith("/conclusions"):
                raise self.mod._HonchoHTTPError(404, "HTTP 404")
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            with self.assertRaises(self.mod._HonchoHTTPError) as ctx:
                self.mod.handle_tool_call(
                    "honcho_conclude",
                    {"peer": "government-tenders", "conclusion": "still 404"},
                )
        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertEqual(sum(1 for _, u, _ in calls if u.endswith("/conclusions")), 2)
        self.assertEqual(sum(1 for _, u, _ in calls if u.endswith("/peers")), 2)

    def test_conclude_non_404_errors_do_not_provision_peers(self):
        for code in (401, 403, 422, 500):
            calls = []

            def fake_http(method, url, api_key, body=None, timeout=30.0, code=code):
                calls.append((method, url, body))
                raise self.mod._HonchoHTTPError(code, f"HTTP {code}")

            with (
                mock.patch.dict(os.environ, self._base_env(), clear=False),
                mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
            ):
                with self.assertRaises(self.mod._HonchoHTTPError):
                    self.mod.handle_tool_call(
                        "honcho_conclude",
                        {"peer": "government-tenders", "conclusion": "fail"},
                    )
            self.assertEqual(len(calls), 1)
            self.assertFalse(any(u.endswith("/peers") for _, u, _ in calls))

    def test_allowed_peers_blocks_before_any_http_or_provision(self):
        with (
            mock.patch.dict(
                os.environ,
                self._base_env(HONCHO_ALLOWED_PEERS="dotfiles,antigravity"),
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call(
                    "honcho_conclude",
                    {"peer": "government-tenders", "conclusion": "blocked"},
                )
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call(
                    "honcho_conclude",
                    {"peer": "dotfiles", "observer": "intruder", "conclusion": "blocked"},
                )
            http_mock.assert_not_called()

    def test_invalid_peer_and_observer_ids_rejected_before_http(self):
        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            for bad in ("..", "foo/bar"):
                with self.assertRaises(ValueError):
                    self.mod.handle_tool_call("honcho_conclude", {"peer": bad, "conclusion": "x"})
                with self.assertRaises(ValueError):
                    self.mod.handle_tool_call(
                        "honcho_conclude",
                        {"peer": "dotfiles", "observer": bad, "conclusion": "x"},
                    )
            for bad_id in ("..", "foo/bar", "bad peer!", ""):
                with self.assertRaises(ValueError):
                    self.mod._ensure_peer("http://100.64.0.16:18000", "hermes-personal", bad_id, "tok-test")
            http_mock.assert_not_called()

    def test_auto_provision_disabled_reraises_404(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            raise self.mod._HonchoHTTPError(404, "HTTP 404")

        with (
            mock.patch.dict(
                os.environ,
                self._base_env(HONCHO_AUTO_PROVISION_PEERS="0"),
                clear=False,
            ),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            with self.assertRaises(self.mod._HonchoHTTPError):
                self.mod.handle_tool_call(
                    "honcho_conclude",
                    {"peer": "government-tenders", "conclusion": "no auto"},
                )
        self.assertEqual(len(calls), 1)

    def test_profile_card_put_lazy_404_and_gate(self):
        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            with self.assertRaises(RuntimeError):
                self.mod.handle_tool_call("honcho_profile", {"peer": "government-tenders", "card": ["a"]})
            http_mock.assert_not_called()

        ok_calls = []

        def fake_ok(method, url, api_key, body=None, timeout=30.0):
            ok_calls.append((method, url, body))
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, self._base_env(HONCHO_ENABLE_CARD_PUT="1"), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_ok),
        ):
            self.mod.handle_tool_call("honcho_profile", {"peer": "government-tenders", "card": ["fact"]})
        self.assertEqual(len(ok_calls), 1)

        retry_calls = []

        def fake_404(method, url, api_key, body=None, timeout=30.0):
            retry_calls.append((method, url, body))
            if method == "PUT" and len(retry_calls) == 1:
                raise self.mod._HonchoHTTPError(404, "HTTP 404")
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, self._base_env(HONCHO_ENABLE_CARD_PUT="1"), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_404),
        ):
            res = self.mod.handle_tool_call(
                "honcho_profile",
                {"peer": "government-tenders", "target": "antigravity", "card": ["fact"]},
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            [c[2] for c in retry_calls if c[1].endswith("/peers")],
            [{"id": "government-tenders"}, {"id": "antigravity"}],
        )
        self.assertEqual(sum(1 for c in retry_calls if c[0] == "PUT"), 2)

    def test_reads_and_deletes_never_provision_peers_on_404(self):
        calls = []

        def fake_404(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            raise self.mod._HonchoHTTPError(404, "HTTP 404")

        invocations = [
            ("honcho_context", {"peer": "government-tenders"}),
            ("honcho_profile", {"peer": "government-tenders"}),
            ("honcho_search", {"peer": "government-tenders", "query": "okpd2"}),
            ("honcho_reasoning", {"peer": "government-tenders", "query": "status?"}),
            ("honcho_conclude", {"peer": "government-tenders", "list": True}),
            ("honcho_conclude", {"delete_id": "conc-123"}),
        ]
        with (
            mock.patch.dict(os.environ, self._base_env(HONCHO_ENABLE_DELETE="1"), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_404),
        ):
            for tool_name, tool_args in invocations:
                with self.assertRaises(self.mod._HonchoHTTPError):
                    self.mod.handle_tool_call(tool_name, tool_args)

        self.assertEqual(len(calls), len(invocations))
        self.assertFalse(any(u.endswith("/peers") for _, u, _ in calls))

    def test_provision_peer_helper(self):
        calls = []

        def fake_http(method, url, api_key, body=None, timeout=30.0):
            calls.append((method, url, body))
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, self._base_env(), clear=False),
            mock.patch.object(self.mod, "_http_json", side_effect=fake_http),
        ):
            res_no_card = self.mod.provision_peer("government-tenders")
            self.assertEqual(
                res_no_card,
                {
                    "ok": True,
                    "workspace_id": "hermes-personal",
                    "peer_id": "government-tenders",
                    "card_updated": False,
                    "card_count": 0,
                },
            )
            self.assertNotIn("api_key", res_no_card)

            res_with_card = self.mod.provision_peer("government-tenders", card=[" item 1 ", "item 2"])
            self.assertEqual(
                res_with_card,
                {
                    "ok": True,
                    "workspace_id": "hermes-personal",
                    "peer_id": "government-tenders",
                    "card_updated": True,
                    "card_count": 2,
                },
            )
            self.assertNotIn("api_key", res_with_card)

        self.assertEqual(
            calls,
            [
                ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers", {"id": "government-tenders"}),
                ("POST", "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers", {"id": "government-tenders"}),
                (
                    "PUT",
                    "http://100.64.0.16:18000/v3/workspaces/hermes-personal/peers/government-tenders/card",
                    {"peer_card": ["item 1", "item 2"]},
                ),
            ],
        )

        with (
            mock.patch.dict(os.environ, self._base_env(HONCHO_ALLOWED_PEERS="dotfiles"), clear=False),
            mock.patch.object(self.mod, "_http_json") as http_mock,
        ):
            with self.assertRaises(RuntimeError):
                self.mod.provision_peer("government-tenders")
            for bad_card in ("not-a-list", ["", "ok"], [123]):
                with self.assertRaises(ValueError):
                    self.mod.provision_peer("dotfiles", card=bad_card)
            for bad_peer in ("..", "foo/bar", "bad peer!"):
                with self.assertRaises(ValueError):
                    self.mod.provision_peer(bad_peer)
            http_mock.assert_not_called()

    def test_factory_ctl_honcho_provision_cli(self):
        factory_ctl_path = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
        loader = importlib.machinery.SourceFileLoader("factory_ctl_mod", str(factory_ctl_path))
        spec = importlib.util.spec_from_loader("factory_ctl_mod", loader)
        fc_mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(fc_mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            card_file = root / "card.json"
            card_file.write_text(json.dumps(["fact 1", "fact 2"]), encoding="utf-8")
            bad_card_file = root / "bad.json"
            bad_card_file.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
            sym_card_file = root / "sym.json"
            sym_card_file.symlink_to(card_file)

            fake_mcp = mock.MagicMock()
            fake_mcp.provision_peer.return_value = {
                "ok": True,
                "workspace_id": "hermes-personal",
                "peer_id": "government-tenders",
                "card_updated": True,
                "card_count": 2,
            }
            stdout = io.StringIO()
            with (
                mock.patch.object(fc_mod, "_load_honcho_mcp_module", return_value=fake_mcp),
                mock.patch("sys.stdout", stdout),
            ):
                ns = fc_mod.argparse.Namespace(peer="government-tenders", card_file=str(card_file), json=True)
                rc = fc_mod.cmd_honcho_provision(ns)
            self.assertEqual(rc, 0)
            fake_mcp.provision_peer.assert_called_once_with("government-tenders", card=["fact 1", "fact 2"])
            out_json = json.loads(stdout.getvalue())
            self.assertEqual(out_json["peer_id"], "government-tenders")
            self.assertEqual(out_json["card_count"], 2)

            with self.assertRaises(ValueError):
                fc_mod.cmd_honcho_provision(
                    fc_mod.argparse.Namespace(peer="government-tenders", card_file=str(bad_card_file), json=False)
                )
            with self.assertRaises(ValueError):
                fc_mod.cmd_honcho_provision(
                    fc_mod.argparse.Namespace(peer="government-tenders", card_file=str(sym_card_file), json=False)
                )


if __name__ == "__main__":
    unittest.main()
