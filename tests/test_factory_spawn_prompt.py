"""Unit and PTY tests for interactive `factory-ctl spawn` bead prompts."""

from __future__ import annotations

import builtins
import importlib.machinery
import importlib.util
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL_PATH = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.beads import BeadIssue  # noqa: E402

try:
    import pty
except ImportError:
    pty = None

try:
    import readline as _HOST_READLINE
except (ImportError, OSError):
    _HOST_READLINE = None

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-spawn-prompt-env-")
    base = Path(_TEST_ENV_TMPDIR.name)
    overrides = {
        "FACTORY_FLEET_CONFIG": str(base / "fleet.json"),
        "FACTORY_PROACTIVE_CONFIG": str(base / "proactive.json"),
        "FACTORY_KUBE_WATCH_CONFIG": str(base / "kube-watch.json"),
        "FACTORY_WIKI_CONFIG": str(base / "wiki.json"),
        "FACTORY_RELEASES_CONFIG": str(base / "releases.json"),
        "FACTORY_GATES_CONFIG": str(base / "gates.json"),
        "FACTORY_EXPERIMENTS_CONFIG": str(base / "experiments.json"),
        "FACTORY_JEV_ACTIVE_GATES": "none",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": str(base / "xdg-config"),
    }
    _TEST_ENV_PATCH = mock.patch.dict(os.environ, overrides, clear=False)
    _TEST_ENV_PATCH.start()


def tearDownModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    if _TEST_ENV_PATCH is not None:
        _TEST_ENV_PATCH.stop()
        _TEST_ENV_PATCH = None
    if _TEST_ENV_TMPDIR is not None:
        _TEST_ENV_TMPDIR.cleanup()
        _TEST_ENV_TMPDIR = None


def _load_factory_ctl_module() -> Any:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_spawn_prompt_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_fake_stream(*, is_tty: bool) -> Any:
    stream = types.SimpleNamespace()
    stream.isatty = lambda: is_tty
    return stream


def _read_until(master_fd: int, marker: bytes, buf: bytearray, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while marker not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {marker!r}; buffer={bytes(buf)!r}")
        ready, _, _ = select.select([master_fd], [], [], remaining)
        if not ready:
            continue
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
    if marker not in buf:
        raise AssertionError(f"Stream ended before {marker!r}; buffer={bytes(buf)!r}")


def _run_prompt_in_pty(steps: list[tuple[bytes, bytes]], term: str = "xterm-256color") -> dict[str, Any]:
    assert pty is not None
    with tempfile.TemporaryDirectory(prefix="factory-spawn-pty-") as tmp:
        result_path = Path(tmp) / "result.json"
        runner = (
            "import importlib.machinery, importlib.util, json, sys\n"
            "from pathlib import Path\n"
            "loader = importlib.machinery.SourceFileLoader('fc_pty', sys.argv[1])\n"
            "spec = importlib.util.spec_from_loader(loader.name, loader)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "loader.exec_module(mod)\n"
            "captured = {}\n"
            "def fake_create(repo_root, title, description='', priority=2):\n"
            "    captured.update(title=title, description=description, priority=priority)\n"
            "    return mod.BeadIssue(id='demo-1', title=title, status='open', priority=priority, repo='demo', repo_path=str(repo_root), description=description)\n"
            "mod.create_bead = fake_create\n"
            "res = mod._prompt_new_bead(Path(sys.argv[2]))\n"
            "Path(sys.argv[3]).write_text(json.dumps({'captured': captured, 'returned': res is not None}), encoding='utf-8')\n"
        )
        env = dict(os.environ)
        env["TERM"] = term
        env["INPUTRC"] = "/dev/null"
        env["PYTHONIOENCODING"] = "utf-8"
        if not any(env.get(k, "").lower().endswith("utf-8") or env.get(k, "").lower().endswith("utf8") for k in ("LC_ALL", "LC_CTYPE", "LANG")):
            env["LC_ALL"] = "C.UTF-8"

        master_fd, slave_fd = pty.openpty()
        proc: subprocess.Popen[bytes] | None = None
        buf = bytearray()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", runner, str(FACTORY_CTL_PATH), tmp, str(result_path)],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = -1

            for prompt_bytes, response_bytes in steps:
                _read_until(master_fd, prompt_bytes, buf)
                os.write(master_fd, response_bytes)

            proc.wait(timeout=5.0)
            if proc.returncode != 0:
                while True:
                    ready, _, _ = select.select([master_fd], [], [], 0.05)
                    if not ready:
                        break
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                raise AssertionError(f"Subprocess exited {proc.returncode}; output={bytes(buf)!r}")
        finally:
            if slave_fd >= 0:
                os.close(slave_fd)
            os.close(master_fd)
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

        return json.loads(result_path.read_text(encoding="utf-8"))


class TestEnableLineEditing(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_factory_ctl_module()

    def test_returns_false_and_skips_import_when_not_tty(self) -> None:
        orig_import = builtins.__import__

        def _forbid_readline(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "readline":
                raise AssertionError("readline should not be imported when stdio is not a TTY")
            return orig_import(name, *args, **kwargs)

        cases = [
            (False, False),
            (False, True),
            (True, False),
        ]
        for stdin_tty, stdout_tty in cases:
            with (
                self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty),
                mock.patch.object(sys, "stdin", _make_fake_stream(is_tty=stdin_tty)),
                mock.patch.object(sys, "stdout", _make_fake_stream(is_tty=stdout_tty)),
                mock.patch.object(builtins, "__import__", side_effect=_forbid_readline),
            ):
                self.assertFalse(self.cli._enable_line_editing())

    def test_returns_false_on_import_error_or_os_error(self) -> None:
        orig_import = builtins.__import__
        for exc in (ImportError("no readline"), OSError("terminal setup failed")):
            def _fail_readline(name: str, *args: Any, _exc: BaseException = exc, **kwargs: Any) -> Any:
                if name == "readline":
                    raise _exc
                return orig_import(name, *args, **kwargs)

            with (
                self.subTest(exc=type(exc).__name__),
                mock.patch.object(sys, "stdin", _make_fake_stream(is_tty=True)),
                mock.patch.object(sys, "stdout", _make_fake_stream(is_tty=True)),
                mock.patch.object(builtins, "__import__", side_effect=_fail_readline),
            ):
                self.assertFalse(self.cli._enable_line_editing())

    def test_returns_true_and_disables_auto_history_when_tty(self) -> None:
        fake_readline = mock.MagicMock()
        fake_readline.set_auto_history = mock.MagicMock()
        with (
            mock.patch.object(sys, "stdin", _make_fake_stream(is_tty=True)),
            mock.patch.object(sys, "stdout", _make_fake_stream(is_tty=True)),
            mock.patch.dict(sys.modules, {"readline": fake_readline}),
        ):
            self.assertTrue(self.cli._enable_line_editing())
        fake_readline.set_auto_history.assert_called_once_with(False)

    def test_returns_true_when_readline_lacks_set_auto_history(self) -> None:
        fake_readline = types.SimpleNamespace()
        with (
            mock.patch.object(sys, "stdin", _make_fake_stream(is_tty=True)),
            mock.patch.object(sys, "stdout", _make_fake_stream(is_tty=True)),
            mock.patch.dict(sys.modules, {"readline": fake_readline}),
        ):
            self.assertTrue(self.cli._enable_line_editing())


class TestPromptNewBeadUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = _load_factory_ctl_module()
        self.repo = Path("/tmp/demo-repo")

    def test_blank_title_cancels_without_creating_bead(self) -> None:
        with (
            mock.patch.object(self.cli, "_enable_line_editing", return_value=False) as enable_spy,
            mock.patch.object(builtins, "input", return_value="   "),
            mock.patch.object(self.cli, "create_bead") as create_spy,
        ):
            self.assertIsNone(self.cli._prompt_new_bead(self.repo))
        enable_spy.assert_called_once_with()
        create_spy.assert_not_called()

    def test_eof_on_title_returns_none(self) -> None:
        with (
            mock.patch.object(self.cli, "_enable_line_editing", return_value=False),
            mock.patch.object(builtins, "input", side_effect=EOFError),
            mock.patch.object(self.cli, "create_bead") as create_spy,
        ):
            self.assertIsNone(self.cli._prompt_new_bead(self.repo))
        create_spy.assert_not_called()

    def test_eof_on_priority_and_description_uses_defaults(self) -> None:
        created = BeadIssue(
            id="demo-1",
            title="Fix cursor",
            status="open",
            priority=2,
            repo="demo-repo",
            repo_path=str(self.repo),
            description="",
        )
        with (
            mock.patch.object(self.cli, "_enable_line_editing", return_value=False),
            mock.patch.object(builtins, "input", side_effect=["  Fix cursor  ", EOFError]),
            mock.patch.object(self.cli, "create_bead", return_value=created) as create_spy,
        ):
            res = self.cli._prompt_new_bead(self.repo)
        self.assertIs(res, created)
        create_spy.assert_called_once_with(self.repo, "Fix cursor", description="", priority=2)

    def test_priority_invalid_and_clamping(self) -> None:
        cases = [
            ("abc", 2),
            ("", 2),
            ("-3", 0),
            ("9", 4),
            ("1", 1),
        ]
        for raw_prio, expected_prio in cases:
            with (
                self.subTest(raw_prio=raw_prio),
                mock.patch.object(self.cli, "_enable_line_editing", return_value=False),
                mock.patch.object(builtins, "input", side_effect=["Task", raw_prio, "Details"]),
                mock.patch.object(self.cli, "create_bead", return_value=None) as create_spy,
            ):
                self.cli._prompt_new_bead(self.repo)
            create_spy.assert_called_once_with(self.repo, "Task", description="Details", priority=expected_prio)


@unittest.skipIf(pty is None or _HOST_READLINE is None, "pty and readline are required")
class TestPromptNewBeadPty(unittest.TestCase):
    def test_csi_cursor_editing_no_history_leak_and_utf8_description(self) -> None:
        title_input = b"ax yz\x1b[D\x1b[D\x1b[D\x1b[D\x1b[3~\x1b[Hb\x1b[Cc\r"
        priority_input = b"\x1b[A\r"
        desc_input = "привт\x1b[Dе\r".encode("utf-8")

        result = _run_prompt_in_pty(
            [
                (b"New bead title (blank to cancel): ", title_input),
                (b"Priority 0-4 [2]: ", priority_input),
                (b"Short description (optional): ", desc_input),
            ],
            term="xterm-256color",
        )
        self.assertTrue(result["returned"])
        self.assertEqual(
            result["captured"],
            {
                "title": "bac yz",
                "priority": 2,
                "description": "привет",
            },
        )

    def test_ss3_left_arrow_moves_cursor(self) -> None:
        result = _run_prompt_in_pty(
            [
                (b"New bead title (blank to cancel): ", b"helo\x1bODl\r"),
                (b"Priority 0-4 [2]: ", b"1\r"),
                (b"Short description (optional): ", b"wrld\x1bOD\x1bOD\x1bODo\r"),
            ],
            term="xterm-256color",
        )
        self.assertTrue(result["returned"])
        self.assertEqual(
            result["captured"],
            {
                "title": "hello",
                "priority": 1,
                "description": "world",
            },
        )


if __name__ == "__main__":
    unittest.main()
