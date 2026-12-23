"""Unit tests for Factory scoped OpenSSH ControlMaster helper."""

from __future__ import annotations

import os
import shlex
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

FACTORY_LIB = (
    Path(__file__).resolve().parent.parent
    / "factory"
    / ".config"
    / "factory"
    / "lib"
)
if str(FACTORY_LIB) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB))

import ssh_mux  # noqa: E402


class SshMuxTests(unittest.TestCase):
    def test_ssh_mux_enabled_env_values(self) -> None:
        self.assertTrue(ssh_mux.ssh_mux_enabled({}))
        self.assertTrue(ssh_mux.ssh_mux_enabled({"FACTORY_SSH_MUX": "1"}))
        self.assertTrue(ssh_mux.ssh_mux_enabled({"FACTORY_SSH_MUX": "true"}))
        for raw in ("0", "false", "FALSE", "no", "off", " off "):
            with self.subTest(raw=raw):
                self.assertFalse(ssh_mux.ssh_mux_enabled({"FACTORY_SSH_MUX": raw}))

    def test_remote_url_classification(self) -> None:
        ssh_urls = [
            "ssh://git@git.butakov.su:2222/org/repo.git",
            "git+ssh://git@git.butakov.su:2222/org/repo.git",
            "git@git.butakov.su:org/repo.git",
            "git.butakov.su:org/repo.git",
            "[::1]:org/repo.git",
        ]
        for url in ssh_urls:
            with self.subTest(ssh=url):
                self.assertTrue(ssh_mux.is_ssh_remote_url(url))
                self.assertTrue(ssh_mux.is_network_remote_url(url))

        http_urls = [
            "https://git.butakov.su/org/repo.git",
            "http://example.com/repo.git",
            "git://example.com/repo.git",
        ]
        for url in http_urls:
            with self.subTest(http=url):
                self.assertFalse(ssh_mux.is_ssh_remote_url(url))
                self.assertTrue(ssh_mux.is_network_remote_url(url))

        local_urls = [
            "",
            "/tmp/bare.git",
            "./local/repo",
            "../other/repo",
            "~/repo.git",
            "file:///tmp/bare.git",
            "C:\\repos\\foo.git",
            "C:/repos/foo.git",
        ]
        for url in local_urls:
            with self.subTest(local=url):
                self.assertFalse(ssh_mux.is_ssh_remote_url(url))
                self.assertFalse(ssh_mux.is_network_remote_url(url))

    def test_build_git_ssh_command_flags_and_quoting(self) -> None:
        cmd = ssh_mux.build_git_ssh_command(
            "/tmp/fmux dir/%C",
            persist_s=45,
            connect_timeout_s=12,
            ssh_bin="/usr/bin/ssh",
        )
        tokens = shlex.split(cmd)
        self.assertEqual(
            tokens,
            [
                "/usr/bin/ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPath=/tmp/fmux dir/%C",
                "-o",
                "ControlPersist=45s",
                "-o",
                "ConnectionAttempts=1",
                "-o",
                "ConnectTimeout=12",
            ],
        )

    def test_scoped_ssh_mux_disabled_via_env_or_arg(self) -> None:
        with ssh_mux.ScopedSshMux(env={"FACTORY_SSH_MUX": "0"}) as mux:
            self.assertFalse(mux.active)
            self.assertIsNone(mux.socket_dir)
            self.assertIsNone(mux.git_ssh_command)
            self.assertEqual(mux.env_overlay(), {})

        with ssh_mux.ScopedSshMux(enabled=False, env={}) as mux:
            self.assertFalse(mux.active)
            self.assertIsNone(mux.socket_dir)
            self.assertEqual(mux.env_overlay(), {})

    def test_scoped_ssh_mux_respects_existing_git_ssh_command(self) -> None:
        env = {"GIT_SSH_COMMAND": "ssh -i /custom/key"}
        with ssh_mux.ScopedSshMux(env=env) as mux:
            self.assertFalse(mux.active)
            self.assertIsNone(mux.socket_dir)
            self.assertIsNone(mux.git_ssh_command)
            self.assertEqual(mux.env_overlay(), {})

        with ssh_mux.ScopedSshMux(
            env=env,
            respect_existing_git_ssh_command=False,
        ) as mux:
            self.assertTrue(mux.active)
            self.assertIsNotNone(mux.socket_dir)
            self.assertIn("GIT_SSH_COMMAND", mux.env_overlay())

    def test_scoped_ssh_mux_creates_0700_dir_exits_sockets_and_cleans_up(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            self.assertIs(kwargs.get("stdin"), ssh_mux.subprocess.DEVNULL)
            self.assertEqual(kwargs.get("timeout"), 2.0)
            return None

        with mock.patch.object(ssh_mux.subprocess, "run", side_effect=fake_run):
            with ssh_mux.ScopedSshMux(env={}) as mux:
                self.assertTrue(mux.active)
                assert mux.socket_dir is not None
                assert mux.git_ssh_command is not None
                sock_dir = Path(mux.socket_dir)
                self.assertTrue(sock_dir.is_dir())
                self.assertEqual(stat.S_IMODE(sock_dir.stat().st_mode), 0o700)
                self.assertLess(len(str(sock_dir / ("a" * 40))), 108)
                self.assertEqual(
                    mux.env_overlay(),
                    {"GIT_SSH_COMMAND": mux.git_ssh_command},
                )
                sock_path = sock_dir / "ctrl-sock"
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    srv.bind(str(sock_path))
                finally:
                    srv.close()
                regular_file = sock_dir / "ignore-me.txt"
                regular_file.write_text("x", encoding="utf-8")

            self.assertFalse(sock_dir.exists())
            self.assertFalse(mux.active)
            self.assertIsNone(mux.socket_dir)
            self.assertIsNone(mux.git_ssh_command)

        self.assertEqual(
            calls,
            [
                [
                    "ssh",
                    "-O",
                    "exit",
                    "-o",
                    f"ControlPath={sock_path}",
                    "dummy",
                ]
            ],
        )

    def test_scoped_ssh_mux_cleans_up_even_if_exit_command_raises(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fmux-parent-") as parent:
            with mock.patch.object(
                ssh_mux.subprocess,
                "run",
                side_effect=OSError("ssh missing"),
            ):
                with self.assertRaises(RuntimeError):
                    with ssh_mux.ScopedSshMux(
                        env={},
                        socket_parent_dir=parent,
                    ) as mux:
                        assert mux.socket_dir is not None
                        sock_dir = Path(mux.socket_dir)
                        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        try:
                            srv.bind(str(sock_dir / "s"))
                        finally:
                            srv.close()
                        raise RuntimeError("boom")
                self.assertFalse(sock_dir.exists())

    def test_scoped_ssh_mux_respects_os_environ_when_env_omitted(self) -> None:
        with mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "0"}, clear=False):
            with ssh_mux.ScopedSshMux() as mux:
                self.assertFalse(mux.active)


if __name__ == "__main__":
    unittest.main()
