#!/usr/bin/env python3
"""Unit tests for rbw-pinentry and rbw-pinentry-reap."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import pty
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
RBW_PINENTRY = REPO_ROOT / "rbw" / ".local" / "bin" / "rbw-pinentry"
RBW_PINENTRY_REAP = REPO_ROOT / "rbw" / ".local" / "bin" / "rbw-pinentry-reap"


def _load_script(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class RbwPinentryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pinentry = _load_script(RBW_PINENTRY, "rbw_pinentry_mod")

    def test_executable_bits(self):
        for script in (RBW_PINENTRY, RBW_PINENTRY_REAP):
            mode = script.stat().st_mode
            self.assertIn(stat.S_IMODE(mode), (0o755, 0o775), msg=str(script))

    def test_parse_and_normalize_args_timeout_rewriting(self):
        cases = [
            (["--timeout", "0"], ["--timeout", "60"], 60),
            (["-o", "0"], ["--timeout", "60"], 60),
            (["--timeout=0"], ["--timeout", "60"], 60),
            ([], ["--timeout", "60"], 60),
            (["--timeout", "999"], ["--timeout", "120"], 120),
            (["--timeout", "15"], ["--timeout", "15"], 15),
            (["-o", "30", "--timeout=10", "-o", "0"], ["--timeout", "10"], 10),
            (
                ["-T", "/dev/pts/3", "--display", ":0", "--", "--extra"],
                ["-T", "/dev/pts/3", "--display", ":0", "--timeout", "60", "--", "--extra"],
                60,
            ),
        ]
        for raw, expected_args, expected_timeout in cases:
            with self.subTest(raw=raw):
                norm, tty, disp, eff = self.pinentry.parse_and_normalize_args(
                    raw, default_timeout=60, max_timeout=120
                )
                self.assertEqual(norm, expected_args)
                self.assertEqual(eff, expected_timeout)
                if "-T" in raw:
                    self.assertEqual(tty, "/dev/pts/3")
                if "--display" in raw:
                    self.assertEqual(disp, ":0")

    def test_is_live_tty_real_pty_and_non_tty_rejection(self):
        master_fd, slave_fd = pty.openpty()
        try:
            slave_path = os.ttyname(slave_fd)
            self.assertTrue(self.pinentry.is_live_tty(slave_path))
        finally:
            os.close(slave_fd)
            os.close(master_fd)

        self.assertFalse(self.pinentry.is_live_tty(slave_path))
        self.assertFalse(self.pinentry.is_live_tty("/dev/null"))
        with tempfile.NamedTemporaryFile() as tmp:
            self.assertFalse(self.pinentry.is_live_tty(tmp.name))

    def test_fail_closed_assuan_on_dead_missing_or_terminal_pinentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            term_bin = tmp_path / "pinentry-curses"
            term_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            term_bin.chmod(0o755)

            scenarios = [
                (["--ttyname", "/nonexistent/pts/999"], {"DISPLAY": ":0"}),
                ([], {"DISPLAY": "", "WAYLAND_DISPLAY": ""}),
                ([], {"DISPLAY": ":0", "RBW_PINENTRY_REAL": str(term_bin)}),
            ]
            for args, env_overrides in scenarios:
                with self.subTest(args=args, env=env_overrides):
                    env = dict(os.environ)
                    env.update(env_overrides)
                    proc = subprocess.run(
                        [str(RBW_PINENTRY), *args],
                        input="SETDESC Test\nGETPIN\nBYE\n",
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    lines = proc.stdout.splitlines()
                    self.assertEqual(lines[0], "OK Pleased to meet you (rbw-pinentry)")
                    self.assertEqual(lines[1], "OK")
                    self.assertTrue(lines[2].startswith("ERR 83886179 "), msg=lines)
                    self.assertEqual(lines[3], "OK closing connection")

    def test_happy_path_supervision_with_live_pty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            args_log = tmp_path / "args.json"
            fake = tmp_path / "pinentry"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"open({str(args_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                "print('OK Pleased to meet you', flush=True)\n"
                "print('D hunter2', flush=True)\n"
                "print('OK', flush=True)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)

            master_fd, slave_fd = pty.openpty()
            try:
                slave_path = os.ttyname(slave_fd)
                env = dict(os.environ)
                env["RBW_PINENTRY_REAL"] = str(fake)
                proc = subprocess.run(
                    [str(RBW_PINENTRY), "--timeout", "0", "--ttyname", slave_path],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertIn("D hunter2", proc.stdout)
                passed = json.loads(args_log.read_text(encoding="utf-8"))
                self.assertIn("--timeout", passed)
                idx = passed.index("--timeout")
                self.assertEqual(passed[idx + 1], "60")
                self.assertIn(slave_path, passed)
            finally:
                os.close(slave_fd)
                os.close(master_fd)

    def test_mid_prompt_pty_close_kills_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pid_file = tmp_path / "child.pid"
            fake = tmp_path / "pinentry"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import os, time\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)

            master_fd, slave_fd = pty.openpty()
            slave_path = os.ttyname(slave_fd)
            os.close(slave_fd)

            env = dict(os.environ)
            env["RBW_PINENTRY_REAL"] = str(fake)
            proc = subprocess.Popen(
                [str(RBW_PINENTRY), "--timeout", "30", "--ttyname", slave_path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                deadline = time.monotonic() + 3.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists())
                child_pid = int(pid_file.read_text(encoding="utf-8"))
                os.close(master_fd)
                master_fd = -1
                rc = proc.wait(timeout=3.0)
                self.assertNotEqual(rc, 0)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if master_fd >= 0:
                    os.close(master_fd)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)

    def test_hard_wall_clock_timeout_kills_stubborn_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "pinentry"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            master_fd, slave_fd = pty.openpty()
            try:
                slave_path = os.ttyname(slave_fd)
                env = dict(os.environ)
                env["RBW_PINENTRY_REAL"] = str(fake)
                start = time.monotonic()
                rc = self.pinentry.supervise_pinentry(
                    str(fake), ["--timeout", "1", "--ttyname", slave_path], slave_path, effective_timeout=1, grace=0.2
                )
                elapsed = time.monotonic() - start
                self.assertNotEqual(rc, 0)
                self.assertLess(elapsed, 4.0)
            finally:
                os.close(slave_fd)
                os.close(master_fd)

    def test_recursion_guard_skips_self_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self_dir = tmp_path / "first"
            real_dir = tmp_path / "second"
            self_dir.mkdir()
            real_dir.mkdir()
            (self_dir / "pinentry").symlink_to(RBW_PINENTRY)
            real_bin = real_dir / "pinentry"
            real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            real_bin.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{self_dir}{os.pathsep}{real_dir}", "RBW_PINENTRY_REAL": ""}):
                resolved = self.pinentry.resolve_real_pinentry(str(RBW_PINENTRY))
            self.assertEqual(os.path.realpath(resolved), os.path.realpath(real_bin))


class RbwPinentryReapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reaper = _load_script(RBW_PINENTRY_REAP, "rbw_pinentry_reap_mod")

    def _make_proc(
        self,
        proc_root: Path,
        pid: int,
        uid: int,
        ppid: int,
        age_s: int,
        argv: list[str],
        exe_name: str = "pinentry-curses",
        fd_targets: list[str] | None = None,
        uptime_s: int = 10000,
    ) -> None:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "status").write_text(f"Name:\t{exe_name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n", encoding="utf-8")
        clk = os.sysconf("SC_CLK_TCK")
        starttime = max(1, int((uptime_s - age_s) * clk))
        fields = ["S", str(ppid)] + ["0"] * 17 + [str(starttime)]
        (pdir / "stat").write_text(f"{pid} ({exe_name}) " + " ".join(fields) + "\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (pdir / "exe").symlink_to(f"/usr/bin/{exe_name}")
        fd_dir = pdir / "fd"
        fd_dir.mkdir()
        for idx, target in enumerate(fd_targets or []):
            (fd_dir / str(idx)).symlink_to(target)

    def test_synthetic_proc_classification(self):
        uid = os.getuid()
        master_fd, slave_fd = pty.openpty()
        try:
            live_tty = os.ttyname(slave_fd)
            with tempfile.TemporaryDirectory() as tmp:
                proc_root = Path(tmp)
                (proc_root / "uptime").write_text("10000.00 0.00\n", encoding="utf-8")
                self._make_proc(proc_root, 101, uid, 50, 5, ["pinentry-curses", "--ttyname", "/nonexistent/pts/1"])
                self._make_proc(
                    proc_root, 102, uid, 50, 5, ["pinentry-curses"], fd_targets=["/dev/pts/99 (deleted)"]
                )
                self._make_proc(
                    proc_root, 103, uid, 50, 300, ["pinentry-curses", "--timeout", "0", "--ttyname", live_tty]
                )
                self._make_proc(proc_root, 104, uid, 1, 30, ["pinentry-curses", "--timeout", "60", "--ttyname", live_tty])
                self._make_proc(
                    proc_root, 105, uid, 50, 10, ["pinentry-curses", "--timeout", "60", "--ttyname", live_tty]
                )
                self._make_proc(proc_root, 106, uid, 1, 300, ["bash"], exe_name="bash")
                self._make_proc(proc_root, 107, uid + 1, 1, 300, ["pinentry-curses", "--timeout", "0"])

                matches = dict(
                    self.reaper.find_runaway_pinentries(
                        proc_root=proc_root, uid=uid, self_pid=99999, max_age=120, orphan_grace=10
                    )
                )
                self.assertIn(101, matches)
                self.assertIn(102, matches)
                self.assertIn(103, matches)
                self.assertIn(104, matches)
                self.assertNotIn(105, matches)
                self.assertNotIn(106, matches)
                self.assertNotIn(107, matches)
        finally:
            os.close(slave_fd)
            os.close(master_fd)

    def test_dry_run_does_not_kill_and_execute_escalates_to_sigkill(self):
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            (proc_root / "uptime").write_text("10000.00 0.00\n", encoding="utf-8")
            self._make_proc(proc_root, 201, uid, 1, 30, ["pinentry-curses", "--timeout", "0"])

            with mock.patch.object(self.reaper, "reap_pid") as reap_mock:
                rc = self.reaper.main(["--dry-run", "--proc-root", str(proc_root)])
                self.assertEqual(rc, 0)
                reap_mock.assert_not_called()

            stubborn = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "print('ready', flush=True); time.sleep(30)",
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                assert stubborn.stdout is not None
                self.assertEqual(stubborn.stdout.readline().strip(), "ready")
                outcome = self.reaper.reap_pid(stubborn.pid, wait_seconds=0.15)
                self.assertEqual(outcome, "SIGKILL")
                rc = stubborn.wait(timeout=2)
                self.assertEqual(rc, -signal.SIGKILL)
            finally:
                if stubborn.stdout is not None:
                    stubborn.stdout.close()
                if stubborn.poll() is None:
                    stubborn.kill()
                    stubborn.wait(timeout=2)


if __name__ == "__main__":
    unittest.main()
