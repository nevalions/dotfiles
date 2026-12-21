"""Unit tests for Herdr Voice Control router (voice_router.py) and worker (voice_worker.py)."""

from __future__ import annotations

import array
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

MOD_DIR = Path(__file__).resolve().parent.parent / "herdr-app" / ".config" / "herdr-app" / "mods" / "voice-control"
if str(MOD_DIR) not in sys.path:
    sys.path.insert(0, str(MOD_DIR))

import voice_router  # noqa: E402
import voice_worker  # noqa: E402


SAMPLE_CONTEXT = {
    "spaces": [
        {"id": "sp-1", "name": "work", "index": 1, "focused": True},
        {"id": "sp-2", "name": "devops", "index": 2, "focused": False},
        {"id": "sp-3", "name": "staging", "index": 3, "focused": False},
    ],
    "tabs": [
        {"id": "tb-1", "name": "main", "index": 1, "focused": True},
        {"id": "tb-2", "name": "editor", "index": 2, "focused": False},
    ],
    "agents": [
        {"terminal": "term-claude", "name": "claude", "space": "work", "index": 1, "focused": True},
        {"terminal": "term-codex", "name": "codex", "space": "devops", "index": 2, "focused": False},
    ],
    "focused": {
        "space": "sp-1",
        "tab": "tb-1",
        "pane": "pn-1",
        "terminal": "term-claude",
    },
    "mods": ["picker", "factory-hq", "factory-decisions", "factory-deployments", "voice-control"],
}


def make_sine_pcm(freq_hz: float = 440.0, amplitude: int = 12000, samples: int = 800, rate: int = 16000) -> bytes:
    arr = array.array(
        "h",
        (int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / rate)) for i in range(samples)),
    )
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


class XdgSandboxMixin:
    """Isolate XDG env vars and voice_worker/voice_router paths to a TemporaryDirectory."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.xdg_config = self.root / "config"
        self.xdg_state = self.root / "state"
        self.xdg_data = self.root / "data"
        self.xdg_config.mkdir(parents=True, exist_ok=True)
        self.xdg_state.mkdir(parents=True, exist_ok=True)
        self.xdg_data.mkdir(parents=True, exist_ok=True)

        env_patch = {
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
            "XDG_DATA_HOME": str(self.xdg_data),
        }
        self._env_ctx = mock.patch.dict(os.environ, env_patch, clear=False)
        self._env_ctx.start()
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENCODE_GO_API_KEY", "TYPESAFE_API_KEY"):
            os.environ.pop(k, None)

        cfg_dir = self.xdg_config / "herdr-voice-control"
        st_dir = self.xdg_state / "herdr-voice-control"
        dt_dir = self.xdg_data / "herdr-voice-control"
        kokoro_dir = dt_dir / "kokoro"

        self._patches = [
            mock.patch.object(voice_worker, "CONFIG_DIR", cfg_dir),
            mock.patch.object(voice_worker, "CONFIG_PATH", cfg_dir / "config.json"),
            mock.patch.object(voice_worker, "STATE_DIR", st_dir),
            mock.patch.object(voice_worker, "STATE_PATH", st_dir / "state.json"),
            mock.patch.object(voice_worker, "COMMANDS_PATH", st_dir / "commands.jsonl"),
            mock.patch.object(voice_worker, "SKIP_PATH", st_dir / "skip"),
            mock.patch.object(voice_worker, "LOCK_PATH", st_dir / "worker.lock"),
            mock.patch.object(voice_worker, "DATA_DIR", dt_dir),
            mock.patch.object(voice_worker, "VENV_DIR", dt_dir / "venv"),
            mock.patch.object(voice_worker, "KOKORO_DIR", kokoro_dir),
            mock.patch.object(voice_worker, "KOKORO_MODEL_PATH", kokoro_dir / "kokoro-v1.0.onnx"),
            mock.patch.object(voice_worker, "KOKORO_VOICES_PATH", kokoro_dir / "voices-v1.0.bin"),
            mock.patch.object(voice_worker, "HERDR_MODS_DIR", self.xdg_config / "herdr-app" / "mods"),
            mock.patch.object(
                voice_router,
                "ENV_CANDIDATE_PATHS",
                (
                    cfg_dir / ".env",
                    self.xdg_config / "factory" / ".env",
                    self.root / ".hermes" / ".env",
                ),
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._env_ctx.stop()
        self._tmp.cleanup()
        super().tearDown()


class VoiceRouterTests(XdgSandboxMixin, unittest.TestCase):
    def test_space_commands(self) -> None:
        cases = [
            ("switch to space devops", "space.select", {"id": "sp-2"}),
            ("space 2", "space.select", {"index": 2}),
            ("go to space third", "space.select", {"index": 3}),
            ("next space", "space.next", {}),
            ("previous space", "space.prev", {}),
            ("new space infra", "space.new", {"name": "infra"}),
            ("close space", "space.close", {}),
            ("rename space to ops", "space.rename", {"name": "ops"}),
        ]
        for phrase, expected_cmd, expected_args in cases:
            with self.subTest(phrase=phrase):
                d = voice_router.parse_deterministic_command(phrase, SAMPLE_CONTEXT)
                self.assertEqual(d["intent"], "command")
                self.assertEqual(d["command"], expected_cmd)
                self.assertEqual(d["args"], expected_args)

    def test_tab_commands(self) -> None:
        cases = [
            ("new tab logs", "tab.new", {"name": "logs"}),
            ("tab 2", "tab.select", {"index": 2}),
            ("switch to tab editor", "tab.select", {"id": "tb-2"}),
            ("next tab", "tab.next", {}),
            ("prev tab", "tab.prev", {}),
            ("close tab", "tab.close", {}),
            ("settle tab", "tab.settle", {}),
            ("unsettle tab", "tab.unsettle", {}),
            ("rename tab build", "tab.rename", {"name": "build"}),
        ]
        for phrase, expected_cmd, expected_args in cases:
            with self.subTest(phrase=phrase):
                d = voice_router.parse_deterministic_command(phrase, SAMPLE_CONTEXT)
                self.assertEqual(d["intent"], "command")
                self.assertEqual(d["command"], expected_cmd)
                self.assertEqual(d["args"], expected_args)

    def test_pane_commands(self) -> None:
        cases = [
            ("split right", "pane.split", {"direction": "right"}),
            ("split down", "pane.split", {"direction": "down"}),
            ("close pane", "pane.close", {}),
            ("zoom pane", "pane.zoom", {}),
            ("focus left", "pane.go", {"direction": "left"}),
            ("go right", "pane.go", {"direction": "right"}),
            ("swap pane up", "pane.swap", {"direction": "up"}),
            ("rename pane logs", "pane.rename", {"name": "logs"}),
        ]
        for phrase, expected_cmd, expected_args in cases:
            with self.subTest(phrase=phrase):
                d = voice_router.parse_deterministic_command(phrase, SAMPLE_CONTEXT)
                self.assertEqual(d["intent"], "command")
                self.assertEqual(d["command"], expected_cmd)
                self.assertEqual(d["args"], expected_args)

    def test_agent_and_interrupt_commands(self) -> None:
        self.assertEqual(voice_router.parse_deterministic_command("next agent", SAMPLE_CONTEXT)["command"], "agent.next")
        self.assertEqual(voice_router.parse_deterministic_command("previous agent", SAMPLE_CONTEXT)["command"], "agent.prev")

        sel = voice_router.parse_deterministic_command("agent 2", SAMPLE_CONTEXT)
        self.assertEqual(sel["command"], "agent.select")
        self.assertEqual(sel["args"], {"index": 2})

        foc = voice_router.parse_deterministic_command("focus agent claude", SAMPLE_CONTEXT)
        self.assertEqual(foc["command"], "agent.focus")
        self.assertEqual(foc["args"], {"terminal": "term-claude"})

        foc_sp = voice_router.parse_deterministic_command("focus staging", SAMPLE_CONTEXT)
        self.assertEqual(foc_sp["command"], "space.select")
        self.assertEqual(foc_sp["args"], {"id": "sp-3"})

        foc_sp_with_agent = voice_router.parse_deterministic_command("focus devops", SAMPLE_CONTEXT)
        self.assertEqual(foc_sp_with_agent["command"], "space.select")
        self.assertEqual(foc_sp_with_agent["args"], {"id": "sp-2"})

        foc_ag_by_space = voice_router.parse_deterministic_command("focus agent devops", SAMPLE_CONTEXT)
        self.assertEqual(foc_ag_by_space["command"], "agent.focus")
        self.assertEqual(foc_ag_by_space["args"], {"terminal": "term-codex"})

        for phrase in ("stop agent", "interrupt agent", "cancel agent", "interrupt"):
            d = voice_router.parse_deterministic_command(phrase, SAMPLE_CONTEXT)
            self.assertEqual(d["intent"], "interrupt")
            self.assertIsNone(d["terminal"])

        named_int = voice_router.parse_deterministic_command("abort codex", SAMPLE_CONTEXT)
        self.assertEqual(named_int["intent"], "interrupt")
        self.assertEqual(named_int["terminal"], "term-codex")

    def test_mod_app_layout_and_terminal_commands(self) -> None:
        cases = [
            ("open hq", "mod.open", {"name": "factory-hq"}),
            ("open decisions", "mod.open", {"name": "factory-decisions"}),
            ("open deployments", "mod.open", {"name": "factory-deployments"}),
            ("open picker", "mod.open", {"name": "picker"}),
            ("open palette", "app.palette", {}),
            ("open settings", "app.settings", {}),
            ("toggle sidebar", "layout.toggle", {"id": "sidebar"}),
            ("close overlay", "overlay.close", {}),
            ("zoom in", "app.zoom_in", {}),
            ("zoom out", "app.zoom_out", {}),
            ("zoom reset", "app.zoom_reset", {}),
            ("open lazygit", "terminal.open", {"argv": ["lazygit"]}),
            ("open k9s", "terminal.open", {"argv": ["k9s"]}),
            ("open factory-ctl", "terminal.open", {"argv": ["factory-ctl"]}),
            ("search terminal", "terminal.search", {}),
            ("scroll up", "terminal.scroll", {"pages": -0.5}),
            ("scroll down", "terminal.scroll", {"pages": 0.5}),
            ("scroll top", "terminal.scroll", {"to": "top"}),
            ("scroll bottom", "terminal.scroll", {"to": "bottom"}),
        ]
        for phrase, expected_cmd, expected_args in cases:
            with self.subTest(phrase=phrase):
                d = voice_router.parse_deterministic_command(phrase, SAMPLE_CONTEXT)
                self.assertEqual(d["intent"], "command")
                self.assertEqual(d["command"], expected_cmd)
                self.assertEqual(d["args"], expected_args)

    def test_explicit_dictation_prefixes(self) -> None:
        d1 = voice_router.parse_deterministic_command("dictate hello world", SAMPLE_CONTEXT)
        self.assertEqual((d1["intent"], d1["text"], d1["terminal"]), ("dictate", "hello world", None))

        d2 = voice_router.parse_deterministic_command("say please run pytest", SAMPLE_CONTEXT)
        self.assertEqual((d2["intent"], d2["text"], d2["terminal"]), ("dictate", "please run pytest", None))

        d3 = voice_router.parse_deterministic_command("ask claude what failed", SAMPLE_CONTEXT)
        self.assertEqual((d3["intent"], d3["text"], d3["terminal"]), ("dictate", "what failed", "term-claude"))

        d4 = voice_router.parse_deterministic_command("send to codex: fix the lint error", SAMPLE_CONTEXT)
        self.assertEqual((d4["intent"], d4["text"], d4["terminal"]), ("dictate", "fix the lint error", "term-codex"))

        d5 = voice_router.parse_deterministic_command("tell codex to check logs", SAMPLE_CONTEXT)
        self.assertEqual((d5["intent"], d5["text"], d5["terminal"]), ("dictate", "check logs", "term-codex"))

    def test_route_modes(self) -> None:
        # auto: commands -> command, unmatched -> dictate
        self.assertEqual(
            voice_router.parse_deterministic_command("next tab", SAMPLE_CONTEXT, route_mode="auto")["intent"],
            "command",
        )
        self.assertEqual(
            voice_router.parse_deterministic_command("write unit tests now", SAMPLE_CONTEXT, route_mode="auto")["intent"],
            "dictate",
        )

        # commands: commands -> command, unmatched or dictate prefix -> noop
        self.assertEqual(
            voice_router.parse_deterministic_command("next tab", SAMPLE_CONTEXT, route_mode="commands")["intent"],
            "command",
        )
        self.assertEqual(
            voice_router.parse_deterministic_command("write unit tests now", SAMPLE_CONTEXT, route_mode="commands")["intent"],
            "noop",
        )
        self.assertEqual(
            voice_router.parse_deterministic_command("dictate hello", SAMPLE_CONTEXT, route_mode="commands")["intent"],
            "noop",
        )

        # dictate: even commands become dictate
        d = voice_router.parse_deterministic_command("next space", SAMPLE_CONTEXT, route_mode="dictate")
        self.assertEqual(d["intent"], "dictate")
        self.assertEqual(d["text"], "next space")

    def test_safety_validation_blocks_disallowed_commands_and_argvs(self) -> None:
        self.assertNotIn("app.quit", voice_router.ALLOWED_HERDR_COMMANDS)
        self.assertNotIn("window.close", voice_router.ALLOWED_HERDR_COMMANDS)

        self.assertIsNone(voice_router._validate_command_and_args("app.quit", {}))
        self.assertIsNone(voice_router._validate_command_and_args("window.close", {}))
        self.assertIsNone(voice_router._validate_command_and_args("shell.exec", {"cmd": "rm -rf /"}))
        self.assertIsNone(voice_router._validate_command_and_args("terminal.open", {"argv": ["bash"]}))
        self.assertIsNone(voice_router._validate_command_and_args("terminal.open", {"argv": ["/bin/sh", "-c", "id"]}))
        self.assertIsNone(voice_router._validate_command_and_args("terminal.open", {"argv": []}))
        self.assertIsNone(voice_router._validate_command_and_args("pane.split", {"direction": "left"}))
        self.assertIsNone(voice_router._validate_command_and_args("agent.select", {"index": 0}))

        # Allowed terminal.open basenames normalize path to allowed program
        ok = voice_router._validate_command_and_args("terminal.open", {"argv": ["/usr/bin/lazygit", "-p", "."], "place": "right"})
        self.assertEqual(ok, ("terminal.open", {"argv": ["lazygit", "-p", "."], "place": "right"}))

        # Ambiguous "close" or "close window" does not accidentally trigger space.close
        self.assertEqual(
            voice_router.parse_deterministic_command("close window", SAMPLE_CONTEXT, route_mode="commands")["intent"],
            "noop",
        )
        self.assertEqual(
            voice_router.parse_deterministic_command("close space", SAMPLE_CONTEXT, route_mode="commands")["command"],
            "space.close",
        )

    def test_resolve_gemini_api_key_precedence(self) -> None:
        cfg_env, factory_env, hermes_env = voice_router.ENV_CANDIDATE_PATHS
        hermes_env.parent.mkdir(parents=True, exist_ok=True)
        factory_env.parent.mkdir(parents=True, exist_ok=True)
        cfg_env.parent.mkdir(parents=True, exist_ok=True)

        hermes_env.write_text('GEMINI_API_KEY="from-hermes"\n', encoding="utf-8")
        self.assertEqual(voice_router.resolve_gemini_api_key(), "from-hermes")

        factory_env.write_text("export GOOGLE_API_KEY='from-factory'\n", encoding="utf-8")
        self.assertEqual(voice_router.resolve_gemini_api_key(), "from-factory")

        cfg_env.write_text("GEMINI_API_KEY=from-voice-cfg\n", encoding="utf-8")
        self.assertEqual(voice_router.resolve_gemini_api_key(), "from-voice-cfg")

        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": "from-env-google"}, clear=False):
            self.assertEqual(voice_router.resolve_gemini_api_key(), "from-env-google")
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "from-env-gemini"}, clear=False):
                self.assertEqual(voice_router.resolve_gemini_api_key(), "from-env-gemini")

    def test_transcribe_and_route_gemini_cases(self) -> None:
        with self.assertRaises(ValueError):
            voice_router.transcribe_and_route_gemini(b"wav", SAMPLE_CONTEXT, "")

        self.assertEqual(
            voice_router.transcribe_and_route_gemini(b"", SAMPLE_CONTEXT, "key-1")["intent"],
            "noop",
        )

        captured: dict[str, object] = {}

        def fake_post_valid(url: str, payload: dict, headers: dict) -> dict:
            captured["url"] = url
            captured["payload"] = payload
            captured["headers"] = headers
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '```json\n{"transcript":"split right","intent":"command","command":"pane.split","args":{"direction":"right"},"terminal":null,"text":"","reason":"split"}\n```'
                                }
                            ]
                        }
                    }
                ]
            }

        res = voice_router.transcribe_and_route_gemini(b"RIFFtest", SAMPLE_CONTEXT, "gem-secret", http_post=fake_post_valid)
        self.assertEqual(res["intent"], "command")
        self.assertEqual(res["command"], "pane.split")
        self.assertEqual(res["args"], {"direction": "right"})
        self.assertEqual(res["transcript"], "split right")
        self.assertEqual(captured["headers"]["x-goog-api-key"], "gem-secret")

        # Unsafe command from Gemini falls back to deterministic/dictate
        def fake_post_unsafe(_url: str, _payload: dict, _headers: dict) -> dict:
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "please explain the diff",
                                            "intent": "command",
                                            "command": "app.quit",
                                            "args": {},
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

        unsafe_res = voice_router.transcribe_and_route_gemini(
            b"RIFFtest", SAMPLE_CONTEXT, "gem-secret", route_mode="auto", http_post=fake_post_unsafe
        )
        self.assertEqual(unsafe_res["intent"], "dictate")
        self.assertEqual(unsafe_res["text"], "please explain the diff")

        # Malformed JSON falls back to deterministic parsing of raw text
        def fake_post_malformed(_url: str, _payload: dict, _headers: dict) -> dict:
            return {"candidates": [{"content": {"parts": [{"text": "next space"}]}}]}

        mal_res = voice_router.transcribe_and_route_gemini(
            b"RIFFtest", SAMPLE_CONTEXT, "gem-secret", http_post=fake_post_malformed
        )
        self.assertEqual(mal_res["intent"], "command")
        self.assertEqual(mal_res["command"], "space.next")
        self.assertEqual(mal_res["transcript"], "next space")

    def test_route_text_with_flash(self) -> None:
        self.assertIsNone(voice_router.route_text_with_flash("hello", SAMPLE_CONTEXT, route_mode="dictate"))
        self.assertIsNone(voice_router.route_text_with_flash("hello", SAMPLE_CONTEXT, route_mode="auto"))

        with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "go-key"}, clear=False):
            def ok_post(url: str, payload: dict, headers: dict) -> dict:
                self.assertEqual(url, voice_router.OPENCODE_GO_URL)
                self.assertEqual(headers["Authorization"], "Bearer go-key")
                self.assertEqual(payload["model"], voice_router.OPENCODE_GO_MODEL)
                return {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "intent": "command",
                                        "command": "space.select",
                                        "args": {"id": "sp-2"},
                                        "reason": "go to devops",
                                    }
                                )
                            }
                        }
                    ]
                }

            res = voice_router.route_text_with_flash("take me to devops", SAMPLE_CONTEXT, http_post=ok_post)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["intent"], "command")
            self.assertEqual(res["command"], "space.select")
            self.assertEqual(res["args"], {"id": "sp-2"})

            def err_post(_url: str, _payload: dict, _headers: dict) -> dict:
                raise urllib.error.URLError("offline")

            self.assertIsNone(voice_router.route_text_with_flash("take me to devops", SAMPLE_CONTEXT, http_post=err_post))

    def test_llm_space_select_name_resolution_and_rejection(self) -> None:
        resolved = voice_router._apply_llm_decision(
            {"intent": "command", "command": "space.select", "args": {"name": "devops"}},
            "switch to devops",
            SAMPLE_CONTEXT,
            "auto",
            "gemini",
        )
        self.assertEqual(resolved["command"], "space.select")
        self.assertEqual(resolved["args"], {"id": "sp-2"})

        rejected = voice_router._apply_llm_decision(
            {"intent": "command", "command": "space.select", "args": {"name": "unknown-space"}},
            "write some code",
            SAMPLE_CONTEXT,
            "auto",
            "gemini",
        )
        self.assertEqual(rejected["intent"], "dictate")

    def test_vendored_jevgate_sha256_matches_manifest(self) -> None:
        mod_dir = Path(voice_router.__file__).resolve().parent
        vendor_path = mod_dir / "jevgate_single.py"
        sha_path = mod_dir / "jevgate_single.sha256"
        expected_sha = sha_path.read_text(encoding="utf-8").strip().split()[0]
        actual_sha = hashlib.sha256(vendor_path.read_bytes()).hexdigest()
        self.assertEqual(actual_sha, expected_sha)

        jg = voice_router.load_jevgate()
        for attr in ("Jev", "Noul", "Choice", "Verdict", "Unsure", "JevHttpError", "JevTransportError"):
            self.assertTrue(hasattr(jg, attr), f"missing {attr} in vendored jevgate_single")

    def test_resolve_typesafe_api_key_precedence(self) -> None:
        cfg_env, factory_env, hermes_env = voice_router.ENV_CANDIDATE_PATHS
        hermes_env.parent.mkdir(parents=True, exist_ok=True)
        factory_env.parent.mkdir(parents=True, exist_ok=True)
        cfg_env.parent.mkdir(parents=True, exist_ok=True)

        self.assertIsNone(voice_router.resolve_typesafe_api_key())

        hermes_env.write_text('TYPESAFE_API_KEY="from-hermes"\n', encoding="utf-8")
        self.assertEqual(voice_router.resolve_typesafe_api_key(), "from-hermes")

        factory_env.write_text("export TYPESAFE_API_KEY='from-factory'\n", encoding="utf-8")
        self.assertEqual(voice_router.resolve_typesafe_api_key(), "from-factory")

        cfg_env.write_text("TYPESAFE_API_KEY=from-voice-cfg\n", encoding="utf-8")
        self.assertEqual(voice_router.resolve_typesafe_api_key(), "from-voice-cfg")

        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "from-env-typesafe"}, clear=False):
            self.assertEqual(voice_router.resolve_typesafe_api_key(), "from-env-typesafe")

    def test_jev_post_adapter_error_translation(self) -> None:
        jg = voice_router.load_jevgate()

        http_err = urllib.error.HTTPError(
            "https://api.typesafe.ai/v1/systemone",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":"invalid api key"}'),
        )
        try:
            with mock.patch.object(voice_router, "_default_http_post", side_effect=http_err):
                with self.assertRaises(jg.JevHttpError) as ctx:
                    voice_router._jev_post_adapter("https://api.typesafe.ai/v1/systemone", {"x": 1}, "ts-key", 5.0)
            self.assertEqual(ctx.exception.status, 401)
            self.assertIn("invalid api key", ctx.exception.text)
        finally:
            http_err.close()

        with mock.patch.object(
            voice_router,
            "_default_http_post",
            side_effect=RuntimeError("HTTP 401: Unauthorized"),
        ):
            with self.assertRaises(jg.JevHttpError) as ctx_rt:
                voice_router._jev_post_adapter("https://api.typesafe.ai/v1/systemone", {"x": 1}, "ts-key", 5.0)
        self.assertEqual(ctx_rt.exception.status, 401)

        for timeout_exc in (
            TimeoutError("timed out"),
            subprocess.TimeoutExpired(cmd="curl", timeout=5.0),
            urllib.error.URLError(TimeoutError("timed out")),
            RuntimeError("curl HTTP POST failed (28): Operation timed out"),
        ):
            with self.subTest(timeout_exc=type(timeout_exc).__name__):
                with mock.patch.object(voice_router, "_default_http_post", side_effect=timeout_exc):
                    with self.assertRaises(jg.JevTransportError) as ctx_to:
                        voice_router._jev_post_adapter("https://api.typesafe.ai/v1/systemone", {"x": 1}, "ts-key", 5.0)
                self.assertEqual(ctx_to.exception.reason, "timeout")

        for transport_exc in (
            urllib.error.URLError("connection refused"),
            OSError("network unreachable"),
            RuntimeError("curl HTTP POST failed (7): Failed to connect"),
        ):
            with self.subTest(transport_exc=type(transport_exc).__name__):
                with mock.patch.object(voice_router, "_default_http_post", side_effect=transport_exc):
                    with self.assertRaises(jg.JevTransportError) as ctx_tr:
                        voice_router._jev_post_adapter("https://api.typesafe.ai/v1/systemone", {"x": 1}, "ts-key", 5.0)
                self.assertEqual(ctx_tr.exception.reason, "transport")

    def _make_fake_jev_client(self, answers_builder):
        jg = voice_router.load_jevgate()

        class FakeJevClient:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            def ask(self, state: str, questions: dict, *, schema_version: int, context=None):
                self.calls.append({"state": state, "questions": questions, "schema_version": schema_version})
                answers = answers_builder(jg, questions)
                meta = {
                    "model": "jev-1.13.0",
                    "model_version": "jev-1.13.0",
                    "latency_ms": 18,
                    "input_tokens": 120,
                    "cost_usd": 0.000005,
                    "unsure": "timeout" if any(isinstance(v, jg.Unsure) for v in answers.values()) else None,
                }
                return jg.Verdict(answers, meta)

        return FakeJevClient()

    def _base_jev_answers(self, jg, questions: dict, **overrides):
        def ch(val: str, conf: float = 0.92):
            return jg.Choice(val, {val: conf}, conf)

        answers = {
            "is_ui_command": jg.Noul(0.05),
            "is_agent_interrupt": jg.Noul(0.05),
            "is_dictation_to_agent": jg.Noul(0.05),
            "ui_command": ch("space.next", 0.20),
            "direction": ch("left", 0.20),
            "split_direction": ch("right", 0.20),
            "terminal_tool": ch("lazygit", 0.20),
            "scroll_action": ch("up", 0.20),
            "is_explicit_destructive_intent": jg.Noul(0.10),
        }
        if "names_specific_space" in questions:
            answers["names_specific_space"] = jg.Noul(0.05)
            answers["target_space"] = ch("sp-1", 0.20)
        if "names_specific_tab" in questions:
            answers["names_specific_tab"] = jg.Noul(0.05)
            answers["target_tab"] = ch("tb-1", 0.20)
        if "names_specific_agent" in questions:
            answers["names_specific_agent"] = jg.Noul(0.05)
            answers["target_agent"] = ch("term-claude", 0.20)
        if "names_specific_mod" in questions:
            answers["names_specific_mod"] = jg.Noul(0.05)
            answers["target_mod"] = ch("picker", 0.20)
        answers.update(overrides)
        return answers

    def test_route_text_with_jev_ui_commands_and_target_resolution(self) -> None:
        cases = [
            (
                "bring up the deployments panel",
                "mod.open",
                {"name": "factory-deployments"},
                lambda jg, q: self._base_jev_answers(
                    jg,
                    q,
                    is_ui_command=jg.Noul(0.95),
                    ui_command=jg.Choice("mod.open", {"mod.open": 0.94}, 0.94),
                    names_specific_mod=jg.Noul(0.91),
                    target_mod=jg.Choice("factory-deployments", {"factory-deployments": 0.92}, 0.92),
                ),
            ),
            (
                "divide this pane vertically downward",
                "pane.split",
                {"direction": "down"},
                lambda jg, q: self._base_jev_answers(
                    jg,
                    q,
                    is_ui_command=jg.Noul(0.93),
                    ui_command=jg.Choice("pane.split", {"pane.split": 0.95}, 0.95),
                    split_direction=jg.Choice("down", {"down": 0.91}, 0.91),
                ),
            ),
            (
                "hop over to devops workspace",
                "space.select",
                {"id": "sp-2"},
                lambda jg, q: self._base_jev_answers(
                    jg,
                    q,
                    is_ui_command=jg.Noul(0.94),
                    ui_command=jg.Choice("space.select", {"space.select": 0.96}, 0.96),
                    names_specific_space=jg.Noul(0.92),
                    target_space=jg.Choice("sp-2", {"sp-2": 0.93}, 0.93),
                ),
            ),
            (
                "take the terminal back to the very top",
                "terminal.scroll",
                {"to": "top"},
                lambda jg, q: self._base_jev_answers(
                    jg,
                    q,
                    is_ui_command=jg.Noul(0.91),
                    ui_command=jg.Choice("terminal.scroll", {"terminal.scroll": 0.93}, 0.93),
                    scroll_action=jg.Choice("top", {"top": 0.92}, 0.92),
                ),
            ),
            (
                "jump focus over to codex",
                "agent.focus",
                {"terminal": "term-codex"},
                lambda jg, q: self._base_jev_answers(
                    jg,
                    q,
                    is_ui_command=jg.Noul(0.92),
                    ui_command=jg.Choice("agent.focus", {"agent.focus": 0.93}, 0.93),
                    names_specific_agent=jg.Noul(0.91),
                    target_agent=jg.Choice("term-codex", {"term-codex": 0.94}, 0.94),
                ),
            ),
        ]
        for transcript, exp_cmd, exp_args, builder in cases:
            with self.subTest(command=exp_cmd):
                client = self._make_fake_jev_client(builder)
                dec = voice_router.route_text_with_jev(transcript, SAMPLE_CONTEXT, jev_client=client)
                self.assertIsNotNone(dec)
                assert dec is not None
                self.assertEqual(dec["intent"], "command")
                self.assertEqual(dec["command"], exp_cmd)
                self.assertEqual(dec["args"], exp_args)
                self.assertEqual(dec["router"], "jev")
                self.assertFalse(dec["needs_confirm"])
                self.assertEqual(dec["jev_meta"]["model"], "jev-1.13.0")
                self.assertIn("ui_command", dec["jev_meta"]["probabilities"])

    def test_route_text_with_jev_dictate_vs_commands_mode(self) -> None:
        client = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_dictation_to_agent=jg.Noul(0.94),
                names_specific_agent=jg.Noul(0.88),
                target_agent=jg.Choice("term-claude", {"term-claude": 0.90}, 0.90),
            )
        )
        auto_dec = voice_router.route_text_with_jev(
            "please refactor the parser module",
            SAMPLE_CONTEXT,
            route_mode="auto",
            jev_client=client,
        )
        self.assertIsNotNone(auto_dec)
        assert auto_dec is not None
        self.assertEqual(auto_dec["intent"], "dictate")
        self.assertEqual(auto_dec["text"], "please refactor the parser module")
        self.assertEqual(auto_dec["terminal"], "term-claude")
        self.assertFalse(auto_dec["needs_confirm"])

        self.assertIsNone(
            voice_router.route_text_with_jev(
                "please refactor the parser module",
                SAMPLE_CONTEXT,
                route_mode="commands",
                jev_client=client,
            )
        )

        # route_mode="dictate" short-circuits before calling Jev
        call_count_before = len(client.calls)
        self.assertIsNone(
            voice_router.route_text_with_jev(
                "open hq",
                SAMPLE_CONTEXT,
                route_mode="dictate",
                jev_client=client,
            )
        )
        self.assertEqual(len(client.calls), call_count_before)

    def test_route_text_with_jev_interrupt_and_destructive_confirm_gating(self) -> None:
        # Interrupt with target_agent matching and is_explicit_destructive_intent < 0.85 -> needs_confirm=True
        ambiguous_int = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_agent_interrupt=jg.Noul(0.92),
                names_specific_agent=jg.Noul(0.91),
                target_agent=jg.Choice("term-codex", {"term-codex": 0.93}, 0.93),
                is_explicit_destructive_intent=jg.Noul(0.72),
            )
        )
        dec_int = voice_router.route_text_with_jev("maybe stop codex for a sec", SAMPLE_CONTEXT, jev_client=ambiguous_int)
        self.assertIsNotNone(dec_int)
        assert dec_int is not None
        self.assertEqual(dec_int["intent"], "interrupt")
        self.assertEqual(dec_int["terminal"], "term-codex")
        self.assertTrue(dec_int["needs_confirm"])

        # Explicit interrupt >= 0.85 -> needs_confirm=False
        explicit_int = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_agent_interrupt=jg.Noul(0.96),
                names_specific_agent=jg.Noul(0.91),
                target_agent=jg.Choice("term-codex", {"term-codex": 0.93}, 0.93),
                is_explicit_destructive_intent=jg.Noul(0.91),
            )
        )
        dec_int_exp = voice_router.route_text_with_jev("kill codex right now", SAMPLE_CONTEXT, jev_client=explicit_int)
        self.assertIsNotNone(dec_int_exp)
        assert dec_int_exp is not None
        self.assertFalse(dec_int_exp["needs_confirm"])

        # DESTRUCTIVE_HERDR_COMMANDS (space.close) gates needs_confirm on destructive_gate (0.85)
        self.assertIn("space.close", voice_router.DESTRUCTIVE_HERDR_COMMANDS)
        soft_close = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_ui_command=jg.Noul(0.91),
                ui_command=jg.Choice("space.close", {"space.close": 0.92}, 0.92),
                is_explicit_destructive_intent=jg.Noul(0.65),
            )
        )
        dec_close_soft = voice_router.route_text_with_jev("probably close this workspace", SAMPLE_CONTEXT, jev_client=soft_close)
        self.assertIsNotNone(dec_close_soft)
        assert dec_close_soft is not None
        self.assertEqual(dec_close_soft["command"], "space.close")
        self.assertTrue(dec_close_soft["needs_confirm"])

        hard_close = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_ui_command=jg.Noul(0.97),
                ui_command=jg.Choice("space.close", {"space.close": 0.96}, 0.96),
                is_explicit_destructive_intent=jg.Noul(0.93),
            )
        )
        dec_close_hard = voice_router.route_text_with_jev("close this space immediately", SAMPLE_CONTEXT, jev_client=hard_close)
        self.assertIsNotNone(dec_close_hard)
        assert dec_close_hard is not None
        self.assertEqual(dec_close_hard["command"], "space.close")
        self.assertFalse(dec_close_hard["needs_confirm"])

    def test_route_text_with_jev_unsure_and_ambiguous_return_none(self) -> None:
        unsure_client = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(jg, q, is_ui_command=jg.Unsure("timeout"))
        )
        self.assertIsNone(voice_router.route_text_with_jev("open hq", SAMPLE_CONTEXT, jev_client=unsure_client))

        multi_true = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_ui_command=jg.Noul(0.88),
                is_agent_interrupt=jg.Noul(0.86),
            )
        )
        self.assertIsNone(voice_router.route_text_with_jev("stop and switch", SAMPLE_CONTEXT, jev_client=multi_true))

        marginal = self._make_fake_jev_client(
            lambda jg, q: self._base_jev_answers(
                jg,
                q,
                is_ui_command=jg.Noul(0.50),
                is_agent_interrupt=jg.Noul(0.50),
                is_dictation_to_agent=jg.Noul(0.50),
            )
        )
        self.assertIsNone(voice_router.route_text_with_jev("hmm", SAMPLE_CONTEXT, jev_client=marginal))

    def test_classify_confirm_reply_deterministic_and_jev(self) -> None:
        self.assertEqual(voice_router.classify_confirm_reply("yes"), "confirm")
        self.assertEqual(voice_router.classify_confirm_reply("Go ahead!"), "confirm")
        self.assertEqual(voice_router.classify_confirm_reply("no"), "cancel")
        self.assertEqual(voice_router.classify_confirm_reply("Never mind"), "cancel")
        self.assertEqual(voice_router.classify_confirm_reply(""), "unclear")
        self.assertEqual(voice_router.classify_confirm_reply("uh maybe"), "unclear")

        jg = voice_router.load_jevgate()

        class FakeConfirmClient:
            def __init__(self, answers: dict) -> None:
                self._answers = answers

            def ask(self, _state, _questions, *, schema_version: int):
                return jg.Verdict(self._answers, {"schema_version": schema_version})

        self.assertEqual(
            voice_router.classify_confirm_reply(
                "yep pull the trigger",
                jev_client=FakeConfirmClient({"is_confirming": jg.Noul(0.91), "is_canceling": jg.Noul(0.05)}),
            ),
            "confirm",
        )
        self.assertEqual(
            voice_router.classify_confirm_reply(
                "hold off on that",
                jev_client=FakeConfirmClient({"is_confirming": jg.Noul(0.04), "is_canceling": jg.Noul(0.93)}),
            ),
            "cancel",
        )
        self.assertEqual(
            voice_router.classify_confirm_reply(
                "not sure",
                jev_client=FakeConfirmClient({"is_confirming": jg.Noul(0.60), "is_canceling": jg.Noul(0.60)}),
            ),
            "unclear",
        )
        self.assertEqual(
            voice_router.classify_confirm_reply(
                "yes and no",
                jev_client=FakeConfirmClient({"is_confirming": jg.Noul(0.90), "is_canceling": jg.Noul(0.90)}),
            ),
            "unclear",
        )
        self.assertEqual(
            voice_router.classify_confirm_reply(
                "pardon",
                jev_client=FakeConfirmClient({"is_confirming": jg.Unsure("timeout"), "is_canceling": jg.Unsure("timeout")}),
            ),
            "unclear",
        )


class VoiceWorkerTests(XdgSandboxMixin, unittest.TestCase):
    def test_pcm_rms_and_level_and_wav_bytes(self) -> None:
        self.assertEqual(voice_worker.pcm_rms_and_level(b""), (0.0, 0))
        self.assertEqual(voice_worker.pcm_rms_and_level(b"\x01"), (0.0, 0))

        silent = b"\x00\x00" * 400
        rms_s, lvl_s = voice_worker.pcm_rms_and_level(silent)
        self.assertEqual(rms_s, 0.0)
        self.assertEqual(lvl_s, 0)

        loud_pcm = make_sine_pcm(amplitude=16000, samples=800)
        rms_l, lvl_l = voice_worker.pcm_rms_and_level(loud_pcm)
        self.assertGreater(rms_l, 10000.0)
        self.assertGreater(lvl_l, 50)
        self.assertLessEqual(lvl_l, 100)

        wav_data = voice_worker.pcm_to_wav_bytes(loud_pcm)
        self.assertEqual(wav_data[:4], b"RIFF")
        self.assertEqual(wav_data[8:12], b"WAVE")
        with wave.open(io.BytesIO(wav_data), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 16000)
            self.assertEqual(wf.readframes(wf.getnframes()), loud_pcm)

    def test_ctl_set_config_persists_config_state_and_commands_jsonl(self) -> None:
        rc = voice_worker.main(
            [
                "--ctl",
                "set_config",
                "--payload",
                json.dumps({"backend": "gemini", "capture_mode": "vad", "tts_enabled": True}),
            ]
        )
        self.assertEqual(rc, 0)

        cfg = json.loads(voice_worker.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(cfg["backend"], "gemini")
        self.assertEqual(cfg["capture_mode"], "vad")
        self.assertEqual(cfg["tts_enabled"], True)

        st = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(st["backend"], "gemini")
        self.assertEqual(st["capture_mode"], "vad")
        self.assertEqual(st["tts_enabled"], True)

        lines = voice_worker.COMMANDS_PATH.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        cmd_entry = json.loads(lines[0])
        self.assertEqual(cmd_entry["action"], "set_config")
        self.assertEqual(cmd_entry["payload"]["backend"], "gemini")

        self.assertEqual(voice_worker.main(["--ctl", "set_config", "--payload", "{bad-json"]), 2)

    def test_run_text_routes_command_and_dictation_with_mocked_subprocesses(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(voice_worker, "collect_context", return_value=SAMPLE_CONTEXT),
            mock.patch.object(voice_worker, "detect_echo_cancel_active", return_value=None),
            mock.patch.object(voice_worker.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(voice_worker.subprocess, "run", side_effect=fake_run),
        ):
            rc_cmd = voice_worker.main(["--run-text", "next space"])
            self.assertEqual(rc_cmd, 0)
            self.assertEqual(calls[-1], ["herdr-app", "do", "space.next", "{}"])

            rc_dict = voice_worker.main(["--run-text", "run the unit tests please"])
            self.assertEqual(rc_dict, 0)
            self.assertEqual(calls[-1], ["hc", "send", "term-claude", "run the unit tests please"])

        st = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "off")
        self.assertEqual(st["last_transcript"], "run the unit tests please")
        kinds = [entry["kind"] for entry in st["log"]]
        self.assertEqual(kinds, ["YOU", "CMD", "YOU", "DICTATE"])

    def test_tts_skip_file_handling(self) -> None:
        self.assertEqual(voice_worker.main(["--ctl", "skip_tts"]), 0)
        self.assertTrue(voice_worker.SKIP_PATH.is_file())

        worker = voice_worker.VoiceWorker()
        worker._clear_skip_file()
        self.assertFalse(voice_worker.SKIP_PATH.exists())

        wav_tmp = self.root / "tts.wav"
        wav_tmp.write_bytes(b"RIFF")

        fake_proc = mock.MagicMock()
        fake_proc.poll.side_effect = [None, 0]
        with (
            mock.patch.object(worker.tts, "synthesize_wav", return_value=str(wav_tmp)),
            mock.patch.object(voice_worker.shutil, "which", return_value="/usr/bin/pw-play"),
            mock.patch.object(voice_worker.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(worker, "_clear_skip_file", wraps=worker._clear_skip_file) as clear_spy,
        ):
            # Trigger skip file creation when play_proc starts
            def create_skip(*_args, **_kwargs):
                voice_worker.SKIP_PATH.touch()
                return fake_proc

            with mock.patch.object(voice_worker.subprocess, "Popen", side_effect=create_skip):
                worker._speak("Sent")

        self.assertGreaterEqual(clear_spy.call_count, 2)
        fake_proc.terminate.assert_called()
        self.assertFalse(voice_worker.SKIP_PATH.exists())
        self.assertFalse(wav_tmp.exists())

    def test_ptt_and_vad_worker_state_transitions(self) -> None:
        worker = voice_worker.VoiceWorker()
        worker.cfg["backend"] = "local"
        worker.caps["faster_whisper_installed"] = False
        worker.caps["whisper_cli_installed"] = False
        worker._last_caps_check = voice_worker.time.time()

        # Missing backend dependencies -> error phase
        worker._start_capture()
        self.assertEqual(worker.state["phase"], "error")
        self.assertIn("Local Whisper not installed", worker.state["error"])

        # Ready dependencies + mocked AudioCapturer -> listening -> hearing -> off (PTT auto-stop)
        worker.caps["faster_whisper_installed"] = True
        worker.cfg["ptt_auto_stop_sec"] = 0.1
        worker.cfg["capture_mode"] = "ptt"

        fake_cap = mock.MagicMock()
        fake_cap.error = ""
        with (
            mock.patch.object(voice_worker, "AudioCapturer", return_value=fake_cap),
            mock.patch.object(voice_worker, "collect_context", return_value=SAMPLE_CONTEXT),
        ):
            worker._start_capture()
            self.assertEqual(worker.state["phase"], "listening")

            silent_chunk = b"\x00\x00" * voice_worker.CHUNK_SAMPLES
            speech_chunk = make_sine_pcm(amplitude=15000, samples=voice_worker.CHUNK_SAMPLES)

            # Silence before speech keeps listening
            fake_cap.read_chunk.return_value = silent_chunk
            worker._step_audio()
            self.assertEqual(worker.state["phase"], "listening")
            self.assertFalse(worker._speech_started)

            # Speech transitions to hearing
            fake_cap.read_chunk.return_value = speech_chunk
            worker._step_audio()
            self.assertEqual(worker.state["phase"], "hearing")
            self.assertTrue(worker._speech_started)

            # Trailing silence >= ptt_auto_stop_sec stops capture and processes utterance
            fake_cap.read_chunk.return_value = silent_chunk
            with mock.patch.object(worker, "_stop_capture", wraps=worker._stop_capture) as stop_spy:
                with mock.patch.object(worker, "_process_audio_utterance"):
                    worker._step_audio()
                    worker._step_audio()
                    stop_spy.assert_called_once_with(process_pending=True)
            self.assertEqual(worker.state["phase"], "off")

        # VAD mode: preroll buffers silence, speech enters hearing, pause processes and returns to listening
        worker.cfg["capture_mode"] = "vad"
        worker.cfg["vad_pause_sec"] = 0.1
        fake_cap_vad = mock.MagicMock()
        fake_cap_vad.error = ""
        with (
            mock.patch.object(voice_worker, "AudioCapturer", return_value=fake_cap_vad),
            mock.patch.object(voice_worker, "collect_context", return_value=SAMPLE_CONTEXT),
        ):
            worker._start_capture(mode_override="vad")
            self.assertEqual(worker.state["phase"], "listening")

            fake_cap_vad.read_chunk.return_value = silent_chunk
            worker._step_audio()
            self.assertEqual(len(worker._preroll), 1)
            self.assertFalse(worker._speech_started)

            fake_cap_vad.read_chunk.return_value = speech_chunk
            worker._step_audio()
            self.assertTrue(worker._speech_started)
            self.assertEqual(worker.state["phase"], "hearing")
            self.assertGreaterEqual(len(worker._pcm_buffer), len(silent_chunk))

            fake_cap_vad.read_chunk.return_value = silent_chunk
            with mock.patch.object(worker, "_process_audio_utterance") as proc_spy:
                worker._step_audio()
                worker._step_audio()
                proc_spy.assert_called_once()
            self.assertEqual(worker.state["phase"], "listening")

    def test_socks_proxy_detection_and_curl_post_fallback(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "https_proxy": "socks5h://100.64.0.32:1080",
                "no_proxy": "localhost,127.0.0.1,.local",
            },
            clear=False,
        ):
            self.assertTrue(voice_router._has_socks_proxy_for_url("https://generativelanguage.googleapis.com/v1beta/models"))
            self.assertFalse(voice_router._has_socks_proxy_for_url("http://127.0.0.1:8080/health"))
            self.assertFalse(voice_router._has_socks_proxy_for_url("http://bay.local/api"))

            captured: dict[str, object] = {}

            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["input"] = kwargs.get("input", "")
                return mock.MagicMock(returncode=0, stdout='{"ok": true}\n200', stderr="")

            with (
                mock.patch.object(voice_router.shutil, "which", return_value="/usr/bin/curl"),
                mock.patch.object(voice_router.subprocess, "run", side_effect=fake_run),
            ):
                res = voice_router._default_http_post(
                    "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
                    {"contents": []},
                    {"Content-Type": "application/json", "x-goog-api-key": "AIza-secret-test"},
                    timeout=10.0,
                )
            self.assertEqual(res, {"ok": True})
            self.assertNotIn("AIza-secret-test", " ".join(captured["cmd"]))
            self.assertIn("x-goog-api-key: AIza-secret-test", captured["input"])

            def fake_run_err(cmd, **kwargs):
                return mock.MagicMock(returncode=0, stdout='{"error":{"message":"bad key"}}\n403', stderr="")

            with (
                mock.patch.object(voice_router.shutil, "which", return_value="/usr/bin/curl"),
                mock.patch.object(voice_router.subprocess, "run", side_effect=fake_run_err),
            ):
                with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                    voice_router._default_http_post(
                        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
                        {"contents": []},
                        {"Content-Type": "application/json"},
                    )

    def test_route_transcript_cascade(self) -> None:
        cfg = dict(voice_worker.DEFAULT_CONFIG, jev_enabled=True)

        # 1. Deterministic match skips Jev and Flash
        with (
            mock.patch.object(voice_router, "resolve_typesafe_api_key", return_value="ts-key"),
            mock.patch.object(voice_router, "route_text_with_jev") as jev_spy,
            mock.patch.object(voice_router, "route_text_with_flash") as flash_spy,
        ):
            dec_det = voice_worker.route_transcript("next space", SAMPLE_CONTEXT, "auto", cfg=cfg)
        self.assertEqual(dec_det["command"], "space.next")
        jev_spy.assert_not_called()
        flash_spy.assert_not_called()

        # 2. Unmatched deterministic -> Jev hit skips Flash
        jev_hit = {
            "intent": "command",
            "command": "mod.open",
            "args": {"name": "factory-hq"},
            "terminal": None,
            "text": "",
            "reason": "jev mod.open",
            "router": "jev",
        }
        with (
            mock.patch.object(voice_router, "resolve_typesafe_api_key", return_value="ts-key"),
            mock.patch.object(voice_router, "route_text_with_jev", return_value=jev_hit) as jev_spy,
            mock.patch.object(voice_router, "route_text_with_flash") as flash_spy,
        ):
            dec_jev = voice_worker.route_transcript("show me the factory board", SAMPLE_CONTEXT, "auto", cfg=cfg)
        self.assertEqual(dec_jev, jev_hit)
        jev_spy.assert_called_once()
        flash_spy.assert_not_called()

        # 3. Jev returns None -> Flash fallback in auto mode
        flash_hit = {
            "intent": "command",
            "command": "space.select",
            "args": {"id": "sp-2"},
            "terminal": None,
            "text": "",
            "reason": "flash",
        }
        with (
            mock.patch.object(voice_router, "resolve_typesafe_api_key", return_value="ts-key"),
            mock.patch.object(voice_router, "route_text_with_jev", return_value=None) as jev_spy,
            mock.patch.object(voice_router, "route_text_with_flash", return_value=flash_hit) as flash_spy,
        ):
            dec_flash = voice_worker.route_transcript("take me to devops", SAMPLE_CONTEXT, "auto", cfg=cfg)
        self.assertEqual(dec_flash, flash_hit)
        jev_spy.assert_called_once()
        flash_spy.assert_called_once()

        # 4. Both Jev and Flash return None -> deterministic dictate fallback
        with (
            mock.patch.object(voice_router, "resolve_typesafe_api_key", return_value="ts-key"),
            mock.patch.object(voice_router, "route_text_with_jev", return_value=None),
            mock.patch.object(voice_router, "route_text_with_flash", return_value=None),
        ):
            dec_fb = voice_worker.route_transcript("explain why this test failed", SAMPLE_CONTEXT, "auto", cfg=cfg)
        self.assertEqual(dec_fb["intent"], "dictate")
        self.assertEqual(dec_fb["text"], "explain why this test failed")

    def test_run_text_oneshot_destructive_confirm_and_ctl_cancel(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(voice_worker, "collect_context", return_value=SAMPLE_CONTEXT),
            mock.patch.object(voice_worker, "detect_echo_cancel_active", return_value=None),
            mock.patch.object(voice_worker.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(voice_worker.subprocess, "run", side_effect=fake_run),
        ):
            self.assertEqual(voice_worker.main(["--run-text", "close space"]), 0)
            self.assertEqual(calls, [])

            st_pending = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(st_pending["phase"], "confirming")
            self.assertIsNotNone(st_pending["pending_confirm"])
            self.assertEqual(st_pending["pending_confirm"]["command"], "space.close")
            self.assertEqual(st_pending["pending_confirm"]["summary"], "close space")
            self.assertEqual([e["kind"] for e in st_pending["log"]], ["YOU", "CONFIRM"])

            self.assertEqual(voice_worker.main(["--ctl", "confirm"]), 0)
            self.assertEqual(calls, [["herdr-app", "do", "space.close", "{}"]])

            st_after_confirm = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(st_after_confirm["phase"], "off")
            self.assertIsNone(st_after_confirm["pending_confirm"])
            self.assertEqual(st_after_confirm["log"][-1]["kind"], "CMD")

            # Hold another destructive action and cancel it via --ctl cancel
            self.assertEqual(voice_worker.main(["--run-text", "close tab"]), 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(voice_worker.main(["--ctl", "cancel"]), 0)
            self.assertEqual(len(calls), 1)

            st_after_cancel = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(st_after_cancel["phase"], "off")
            self.assertIsNone(st_after_cancel["pending_confirm"])
            self.assertEqual(st_after_cancel["log"][-1]["text"], "Cancelled")

    def test_worker_pending_confirm_utterance_and_ttl_expiration(self) -> None:
        worker = voice_worker.VoiceWorker()
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(voice_worker.shutil, "which", return_value="/usr/bin/fake"),
            mock.patch.object(voice_worker.subprocess, "run", side_effect=fake_run),
            mock.patch.object(voice_router, "classify_confirm_reply", side_effect=["unclear", "confirm", "cancel"]),
        ):
            worker.state["pending_confirm"] = voice_worker._build_pending_confirm(
                {"intent": "command", "command": "pane.close", "args": {}, "reason": "close pane"},
                {"space": "work", "terminal": "term-claude", "label": "work · term-claude"},
                transcript="close pane",
            )
            worker.set_phase("confirming", level=0)

            # 1. Unclear reply keeps pending_confirm active
            self.assertTrue(worker._handle_pending_confirm_utterance("maybe", SAMPLE_CONTEXT, {}))
            self.assertIsNotNone(worker.state["pending_confirm"])
            self.assertEqual(worker.state["phase"], "confirming")
            self.assertEqual(calls, [])

            # 2. Confirm reply executes and clears pending_confirm
            self.assertTrue(worker._handle_pending_confirm_utterance("yes", SAMPLE_CONTEXT, {}))
            self.assertIsNone(worker.state["pending_confirm"])
            self.assertEqual(worker.state["phase"], "off")
            self.assertEqual(calls, [["herdr-app", "do", "pane.close", "{}"]])

            # 3. Cancel reply clears pending_confirm without executing
            worker.state["pending_confirm"] = voice_worker._build_pending_confirm(
                {"intent": "interrupt", "terminal": "term-codex", "reason": "interrupt"},
                {"space": "devops", "terminal": "term-codex", "label": "devops · term-codex"},
                transcript="stop codex",
            )
            worker.set_phase("confirming", level=0)
            self.assertTrue(worker._handle_pending_confirm_utterance("no", SAMPLE_CONTEXT, {}))
            self.assertIsNone(worker.state["pending_confirm"])
            self.assertEqual(worker.state["phase"], "off")
            self.assertEqual(len(calls), 1)

        # 4. TTL expiration clears pending_confirm and returns False from _handle_pending_confirm_utterance
        expired = {
            "id": "exp-1",
            "intent": "command",
            "command": "space.close",
            "args": {},
            "terminal": None,
            "summary": "close space",
            "created_at": 1000.0,
            "expires_at": 1030.0,
        }
        self.assertTrue(voice_worker._is_pending_confirm_active(expired, now=1010.0))
        self.assertFalse(voice_worker._is_pending_confirm_active(expired, now=1030.0))
        self.assertFalse(voice_worker._is_pending_confirm_active(expired, now=1031.0))

        worker.state["pending_confirm"] = dict(expired)
        worker.set_phase("confirming", level=0)
        self.assertFalse(worker._handle_pending_confirm_utterance("yes", SAMPLE_CONTEXT, {}))
        self.assertIsNone(worker.state["pending_confirm"])
        self.assertEqual(worker.state["phase"], "off")
        self.assertEqual(worker.state["log"][-1]["text"], "Confirmation timed out")

        # Expired pending_confirm on disk is also dropped on VoiceWorker startup
        persisted = voice_worker.default_state(worker.cfg, worker.caps)
        persisted["pending_confirm"] = dict(expired)
        voice_worker._atomic_write_json(voice_worker.STATE_PATH, persisted)
        restarted = voice_worker.VoiceWorker()
        self.assertIsNone(restarted.state["pending_confirm"])

        # Expired pending_confirm blocks --ctl confirm
        voice_worker._atomic_write_json(voice_worker.STATE_PATH, persisted)
        self.assertEqual(voice_worker.main(["--ctl", "confirm"]), 1)
        st_expired_ctl = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
        self.assertIsNone(st_expired_ctl["pending_confirm"])
        self.assertEqual(st_expired_ctl["error"], "Confirmation timed out")

    def test_jev_default_pin_deduplication(self) -> None:
        self.assertEqual(voice_router.DEFAULT_JEV_MODEL, voice_router.load_jevgate().DEFAULT_MODEL)
        self.assertEqual(voice_router.get_default_jev_model(), voice_router.DEFAULT_JEV_MODEL)
        for blank_or_latest in (None, "", "   ", "jev-latest", "JEV-LATEST", "  jev-latest  "):
            with self.subTest(raw=blank_or_latest):
                self.assertEqual(voice_router.resolve_jev_model(blank_or_latest), voice_router.DEFAULT_JEV_MODEL)
        self.assertEqual(voice_router.resolve_jev_model("jev-1.16.0"), "jev-1.16.0")
        self.assertEqual(voice_router.resolve_jev_model("  jev-1.16.0  "), "jev-1.16.0")
        self.assertEqual(
            voice_worker.normalize_config({"jev_model": "jev-latest"})["jev_model"],
            voice_router.DEFAULT_JEV_MODEL,
        )
        self.assertEqual(
            voice_worker.normalize_config({"jev_model": "JEV-LATEST"})["jev_model"],
            voice_router.DEFAULT_JEV_MODEL,
        )
        self.assertEqual(
            voice_worker.normalize_config({"jev_model": "jev-1.16.0"})["jev_model"],
            "jev-1.16.0",
        )


if __name__ == "__main__":
    unittest.main()
