import base64
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
OSC_SCRIPT = ROOT / "agy/.gemini/antigravity-cli/osc7577.py"
FACTORY_OSC_SCRIPT = ROOT / "factory/.config/factory/lib/osc7577.py"
STATUS_SCRIPT = ROOT / "agy/.gemini/antigravity-cli/statusline.py"

spec = importlib.util.spec_from_file_location("agy_osc7577", OSC_SCRIPT)
assert spec is not None and spec.loader is not None
osc7577 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(osc7577)

factory_spec = importlib.util.spec_from_file_location("factory_osc7577", FACTORY_OSC_SCRIPT)
assert factory_spec is not None and factory_spec.loader is not None
factory_osc7577 = importlib.util.module_from_spec(factory_spec)
factory_spec.loader.exec_module(factory_osc7577)

status_spec = importlib.util.spec_from_file_location("agy_statusline_mod", STATUS_SCRIPT)
assert status_spec is not None and status_spec.loader is not None
statusline = importlib.util.module_from_spec(status_spec)
status_spec.loader.exec_module(statusline)


class AgyOsc7577Tests(unittest.TestCase):
    def test_build_osc7577_report_and_clear_format(self):
        token = "secret-token-123"
        seq = osc7577.build_osc7577_report(
            4242,
            ["agy", "--model", "gemini-4-hydrogen-medium", "--resume", "abc-123"],
            token,
            cwd="/tmp/work",
            timestamp=1700000000,
        )
        self.assertTrue(seq.startswith("\x1b]7577;"))
        self.assertTrue(seq.endswith("\x1b\\"))
        inner = seq[len("\x1b]7577;") : -len("\x1b\\")]
        body, mac_part = inner.rsplit(":mac=", 1)
        expected_mac = hashlib.sha256(f"{body}:{token}".encode("utf-8")).hexdigest()
        self.assertEqual(mac_part, expected_mac)

        fields = dict(part.split("=", 1) for part in body.split(":"))
        self.assertEqual(fields["pid"], "4242")
        self.assertEqual(fields["time"], "1700000000")
        decoded_argv = [base64.b64decode(item).decode("utf-8") for item in fields["argv"].split(",")]
        self.assertEqual(decoded_argv, ["agy", "--model", "gemini-4-hydrogen-medium", "--resume", "abc-123"])
        self.assertEqual(base64.b64decode(fields["cwd"]).decode("utf-8"), "/tmp/work")

        clear_seq = osc7577.build_osc7577_clear(4242, token, timestamp=1700000100)
        clear_inner = clear_seq[len("\x1b]7577;") : -len("\x1b\\")]
        clear_body, clear_mac = clear_inner.rsplit(":mac=", 1)
        self.assertEqual(clear_body, "pid=4242:time=1700000100:clear")
        self.assertEqual(clear_mac, hashlib.sha256(f"{clear_body}:{token}".encode("utf-8")).hexdigest())

    def test_sanitize_agy_resume_argv(self):
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                [
                    "agy",
                    "--model",
                    "gemini-4-hydrogen",
                    "--effort",
                    "high",
                    "-c",
                    "--resume=old-1",
                    "--resume",
                    "old-2",
                    "-i",
                    "initial prompt",
                    "--new-project",
                    "--add-dir",
                    "/tmp/extra",
                ],
                "new-session-99",
            ),
            [
                "agy",
                "--model",
                "gemini-4-hydrogen",
                "--effort",
                "high",
                "--add-dir",
                "/tmp/extra",
                "--resume",
                "new-session-99",
            ],
        )

        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                [
                    "agy",
                    "--model",
                    "gemini-4-hydrogen-medium",
                    "--effort",
                    "medium",
                    "--add-dir",
                    "/tmp/extra",
                ],
                "new-session-100",
            ),
            [
                "agy",
                "--model",
                "gemini-4-hydrogen-medium",
                "--add-dir",
                "/tmp/extra",
                "--resume",
                "new-session-100",
            ],
        )

        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                [
                    "agy",
                    "--effort=high",
                    "--model=gemini-pro-orchestrator-neon",
                    "--",
                    "--effort",
                    "literal",
                ],
                "new-session-101",
            ),
            [
                "agy",
                "--model=gemini-pro-orchestrator-neon",
                "--",
                "--effort",
                "literal",
                "--resume",
                "new-session-101",
            ],
        )

        for non_interactive in (
            ["agy", "-p", "hello"],
            ["agy", "-p=hello"],
            ["agy", "--print", "hello"],
            ["agy", "--print=json"],
            ["agy", "--prompt=hello"],
            ["agy", "--hub"],
            ["agy", "--hub", "--hub-port", "4400"],
            ["agy", "--hub-port=4400"],
            ["agy", "conversations", "list"],
            ["agy", "--model", "gemini-4-neon-high", "conversations", "list"],
            ["agy", "mcp", "status"],
            ["agy", "plugins", "list"],
            ["agy", "server", "status"],
            ["agy", "login", "--status"],
            ["agy", "logout"],
            ["agy", "agentview", "--needs-you"],
            ["agy", "help"],
            [],
        ):
            self.assertEqual(osc7577.sanitize_agy_resume_argv(non_interactive, "sess-1"), [])

        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(["agy", "--project", "help", "--agent", "models"], "sess-2"),
            ["agy", "--project", "help", "--resume", "sess-2"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(["agy", "--project", "help", "--agent", "models"], None),
            ["agy", "--project", "help", "--agent", "models"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                [
                    "agy",
                    "--server",
                    "--no-server",
                    "--agent=custom",
                    "--remote-control-name",
                    "models",
                    "--model",
                    "gemini-4-neon-high",
                ],
                "sess-4",
            ),
            [
                "agy",
                "--no-server",
                "--remote-control-name",
                "models",
                "--model",
                "gemini-4-neon-high",
                "--resume",
                "sess-4",
            ],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(["agy", "--agent", "--no-server", "--", "--hub"], "sess-5"),
            ["agy", "--no-server", "--", "--hub", "--resume", "sess-5"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(["agy", "--agent=custom", "--model", "gemini-4-neon-high"], None),
            ["agy", "--agent=custom", "--model", "gemini-4-neon-high"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(["/home/linroot/.local/bin/agy", "--model", "gemini-4-neon-high"], "sess-3"),
            ["agy", "--model", "gemini-4-neon-high", "--resume", "sess-3"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                ["agy", "--model", "gemini-helium-high", "--log-file", "/tmp/cli-factory-a.log"],
                "sess-log-1",
            ),
            ["agy", "--model", "gemini-helium-high", "--log-file", "/tmp/cli-factory-a.log", "--resume", "sess-log-1"],
        )
        self.assertEqual(
            osc7577.sanitize_agy_resume_argv(
                ["agy", "--model", "gemini-helium-high", "--log-file=/tmp/cli-factory-b.log"],
                None,
            ),
            ["agy", "--model", "gemini-helium-high", "--log-file=/tmp/cli-factory-b.log"],
        )

    def test_extract_session_id_from_cmdline(self):
        self.assertEqual(osc7577.extract_session_id_from_cmdline(["agy", "--resume", "conv-1234"]), "conv-1234")
        self.assertEqual(osc7577.extract_session_id_from_cmdline(["agy", "-r", "conv-5678"]), "conv-5678")
        self.assertEqual(osc7577.extract_session_id_from_cmdline(["agy", "--conversation=conv-9999"]), "conv-9999")
        self.assertIsNone(osc7577.extract_session_id_from_cmdline(["agy", "--model", "gemini-4"]))

    def test_proc_discovery_and_emit_for_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc_root = root / "proc"
            state_dir = root / "state"

            p1002 = proc_root / "1002"
            p1002.mkdir(parents=True)
            (p1002 / "cmdline").write_bytes(b"python3\x00statusline.py\x00")
            (p1002 / "stat").write_text("1002 (python3) S 1001 1001 1001 0 -1 0\n", encoding="utf-8")

            p1001 = proc_root / "1001"
            (p1001 / "fd").mkdir(parents=True)
            (p1001 / "cmdline").write_bytes(b"/usr/bin/agy\x00--model\x00gemini-4\x00-c\x00")
            (p1001 / "comm").write_text("agy\n", encoding="utf-8")
            (p1001 / "stat").write_text("1001 (agy) S 1 1001 1001 0 -1 0\n", encoding="utf-8")
            (p1001 / "environ").write_bytes(b"PATH=/usr/bin\x00OSC7577_TOKEN=super-secret-tok\x00")
            work_dir = root / "repo"
            work_dir.mkdir()
            os.symlink(str(work_dir), p1001 / "cwd")
            os.symlink("/dev/pts/42", p1001 / "fd/0")
            os.symlink("/home/u/.gemini/antigravity-cli/conversations/subagent-1111.db", p1001 / "fd/3")
            os.symlink("/home/u/.gemini/antigravity-cli/presence/main-session-2222.lock", p1001 / "fd/4")

            found_pid = osc7577.find_ancestor_agy_pid(1002, proc_root=proc_root)
            self.assertEqual(found_pid, 1001)

            info = osc7577.discover_agy_process_info(1001, proc_root=proc_root)
            assert info is not None
            self.assertEqual(info["session_id"], "main-session-2222")
            self.assertEqual(info["pty_path"], "/dev/pts/42")
            self.assertEqual(info["token"], "super-secret-tok")

            written: list[tuple[str, str]] = []

            def fake_write_pty(pty_path: str, data: str) -> bool:
                written.append((pty_path, data))
                return True

            with (
                mock.patch.object(os, "getppid", return_value=1002),
                mock.patch.object(osc7577, "_write_pty", side_effect=fake_write_pty),
            ):
                emitted = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000000.0,
                )
                self.assertTrue(emitted)
                self.assertEqual(len(written), 1)
                self.assertEqual(written[0][0], "/dev/pts/42")
                self.assertIn("\x1b]7577;pid=1001:", written[0][1])

                emitted_again = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000005.0,
                )
                self.assertFalse(emitted_again)
                self.assertEqual(len(written), 1)

                state_text = (state_dir / "1001.json").read_text(encoding="utf-8")
                self.assertNotIn("super-secret-tok", state_text)

                emitted_later = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000035.0,
                )
                self.assertTrue(emitted_later)
                self.assertEqual(len(written), 2)

                emitted_camel = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}, "conversationId": "hook-conv-9999"},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000036.0,
                )
                self.assertTrue(emitted_camel)
                self.assertEqual(len(written), 3)
                inner = written[2][1][len("\x1b]7577;") : -len("\x1b\\")]
                body = inner.rsplit(":mac=", 1)[0]
                fields = dict(part.split("=", 1) for part in body.split(":"))
                decoded_argv = [base64.b64decode(item).decode("utf-8") for item in fields["argv"].split(",")]
                self.assertIn("hook-conv-9999", decoded_argv)

            with (
                mock.patch.object(os, "getppid", return_value=1002),
                mock.patch.object(osc7577, "_write_pty", side_effect=[False, True]) as retry_mock,
            ):
                failed = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}, "conversationId": "retry-conv-1"},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000040.0,
                )
                self.assertFalse(failed)
                retried = osc7577.emit_for_agy(
                    {"workspace": {"current_dir": str(work_dir)}, "conversationId": "retry-conv-1"},
                    env={},
                    proc_root=proc_root,
                    state_dir=state_dir,
                    now=1700000041.0,
                )
                self.assertTrue(retried)
                self.assertEqual(retry_mock.call_count, 2)

    def test_hook_mode_outputs_empty_json_object(self):
        stdout = io.StringIO()
        stdin = io.StringIO(json.dumps({"cwd": "/tmp/demo", "session_id": "sess-abc"}))
        with (
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(osc7577, "emit_for_agy", return_value=True) as emit_mock,
        ):
            rc = osc7577.main(["--hook"])
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "{}")
        emit_mock.assert_called_once()

    def test_statusline_calls_osc7577_without_altering_output(self):
        payload = {
            "cwd": "/tmp/demo",
            "model": {"display_name": "Gemini 4"},
            "context_window": {"context_window_size": 100_000, "used_percentage": 20},
        }
        stdout = io.StringIO()
        stdin = io.StringIO(json.dumps(payload))
        with (
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.dict(os.environ, {"NO_COLOR": "1"}),
            mock.patch.object(osc7577, "emit_for_agy", side_effect=RuntimeError("boom")),
        ):
            rc = statusline.main()
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "demo | Gemini 4 | [▓▓░░░░░░░░] 20k/100k")

    def test_mac_is_secret_suffix_sha256_for_protocol_compat(self):
        token = "secret-token-123"
        seq = osc7577.build_osc7577_clear(4242, token, timestamp=1700000000)
        inner = seq[len("\x1b]7577;") : -len("\x1b\\")]
        body, mac = inner.rsplit(":mac=", 1)
        self.assertEqual(mac, hashlib.sha256(f"{body}:{token}".encode("utf-8")).hexdigest())
        self.assertNotEqual(mac, hmac.new(token.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest())

    def test_agy_and_factory_osc7577_parity(self):
        for attr in (
            "_AGY_BIN_NAMES",
            "_NON_INTERACTIVE_SUBCOMMANDS",
            "_NON_INTERACTIVE_FLAGS",
            "_NON_INTERACTIVE_PREFIXES",
            "_PRESERVE_VALUE_FLAGS",
            "_PRESERVE_BOOL_FLAGS",
            "_STRIP_BOOL_FLAGS",
            "_STRIP_VALUE_FLAGS",
            "_STRIP_PROMPT_VALUE_FLAGS",
            "_SESSION_FLAGS",
            "_MODEL_EFFORT_SUFFIXES",
            "_FIXED_EFFORT_MODELS",
        ):
            self.assertEqual(getattr(osc7577, attr), getattr(factory_osc7577, attr), attr)

        self.assertEqual(
            osc7577.build_osc7577_report(77, ["agy", "--model", "m1"], "tok", cwd="/tmp", timestamp=1700000000),
            factory_osc7577.build_osc7577_report(77, ["agy", "--model", "m1"], "tok", cwd="/tmp", timestamp=1700000000),
        )
        self.assertEqual(
            osc7577.build_osc7577_clear(77, "tok", timestamp=1700000000),
            factory_osc7577.build_osc7577_clear(77, "tok", timestamp=1700000000),
        )
        self.assertEqual(
            osc7577.extract_session_id_from_cmdline(["agy", "--conversation=sess-42"]),
            factory_osc7577.extract_session_id_from_cmdline(["agy", "--conversation=sess-42"]),
        )

        sanitize_cases = [
            (["agy", "--model", "gemini-4-neon-high", "--effort", "high", "--agent", "reviewer", "--no-server"], "sess-2"),
            (["agy", "--model", "gemini-4-neon-high", "--agent=reviewer", "--sandbox"], "sess-2"),
            (["agy", "--model", "gemini-4-neon", "--agent=reviewer", "--agent", "backup"], None),
            (["agy", "--agent", "--no-server", "--", "--hub", "--hub-port", "4400"], "sess-5"),
            (["agy", "--hub"], "sess-1"),
            (["agy", "--hub=1", "--model", "m1"], "sess-1"),
            (["agy", "--hub-port", "4400"], "sess-1"),
            (["agy", "--hub-port=4400"], "sess-1"),
            (["agy", "--project", "help", "--agent", "models"], None),
            (["agy", "--project", "help", "--agent", "models"], "sess-2"),
            (["agy", "--model", "gemini-helium-high", "--log-file", "/tmp/cli-factory-a.log"], "sess-log-1"),
            (["agy", "--model", "gemini-helium-high", "--log-file=/tmp/cli-factory-b.log"], None),
        ]
        for cmdline, sid in sanitize_cases:
            self.assertEqual(
                osc7577.sanitize_agy_resume_argv(cmdline, sid),
                factory_osc7577.sanitize_agy_resume_argv(cmdline, sid),
                (cmdline, sid),
            )

        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy_home"
            (agy_home / "conversations").mkdir(parents=True)
            (agy_home / "conversations" / "sess-valid-1.db").write_text("", encoding="utf-8")

            resume_arg_cases = [
                (["--model", "m1", "--hub", "--hub-port", "4400", "--agent", "reviewer", "--no-server"], "sess-valid-1"),
                (["--model", "m1", "--hub=true", "--hub-port=4400", "--agent=reviewer", "--sandbox"], "sess-valid-1"),
                (["--model", "m1", "--agent", "reviewer", "--agent=extra", "--settings", "{}"], "sess-missing"),
                (["--agent", "--no-server", "--", "--hub", "--agent", "literal"], "sess-valid-1"),
                (["--model", "gemini-4-hydrogen-high", "--effort", "high", "--add-dir", "/tmp/d"], None),
                (["--model", "gemini-helium-high", "--log-file", "/tmp/cli-factory-a.log", "--no-server"], "sess-valid-1"),
                (["--model", "gemini-helium-high", "--log-file=/tmp/cli-factory-b.log", "--sandbox"], "sess-valid-1"),
            ]
            for base_args, sid in resume_arg_cases:
                self.assertEqual(
                    osc7577.build_agy_resume_args(base_args, sid, agy_home=agy_home),
                    factory_osc7577.build_agy_resume_args(base_args, sid, agy_home=agy_home),
                    (base_args, sid),
                )


class AgyOsc7577StateDirTests(unittest.TestCase):
    def test_secure_state_dir_creates_owner_only_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state"
            result = osc7577._secure_state_dir(path)
            self.assertEqual(result, path)
            info = path.lstat()
            self.assertTrue(stat.S_ISDIR(info.st_mode))
            self.assertEqual(info.st_uid, os.getuid())
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)

    def test_secure_state_dir_accepts_existing_0700_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state"
            path.mkdir(mode=0o700)
            self.assertEqual(osc7577._secure_state_dir(path), path)

    def test_secure_state_dir_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir(mode=0o700)
            link = Path(tmp) / "state"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(OSError):
                osc7577._secure_state_dir(link)

    def test_secure_state_dir_tightens_owner_0755_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state"
            path.mkdir(mode=0o755)
            result = osc7577._secure_state_dir(path)
            self.assertEqual(result, path)
            self.assertEqual(stat.S_IMODE(path.lstat().st_mode), 0o700)

    def test_secure_state_dir_rejects_foreign_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state"
            path.mkdir(mode=0o700)
            with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaises(OSError):
                    osc7577._secure_state_dir(path)

    def test_write_dedup_state_uses_secure_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(mode=0o755)
            with mock.patch.object(osc7577, "_secure_state_dir", wraps=osc7577._secure_state_dir) as secure_mock:
                osc7577._write_dedup_state(state_dir, 1234, "td", "rd", 1700000000.0)
            secure_mock.assert_called_once_with(state_dir)
            self.assertTrue((state_dir / "1234.json").exists())
            self.assertEqual(stat.S_IMODE(state_dir.lstat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
