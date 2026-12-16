#!/usr/bin/env python3
"""Unit tests for the shared colab strict HTTP proxy wrapper in zshrc/.zshrc."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
ZSHRC_PATH = REPO_ROOT / "zshrc" / ".zshrc"


def _extract_colab_functions() -> str:
    text = ZSHRC_PATH.read_text(encoding="utf-8")
    start = text.index("_colab_default_proxy() {")
    end = text.index("\n# opencode wrapper", start)
    return text[start:end]


class ZshrcColabProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.funcs = _extract_colab_functions()
        self.env = {
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.root),
        }
        self._write_fake_colab()
        self._write_fake_systemctl(active=set())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_exe(self, name: str, body: str) -> Path:
        path = self.bin_dir / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def _write_fake_colab(self) -> None:
        self._write_exe(
            "colab",
            'printf "INVOKED=1\\n"\n'
            'for var in HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy NO_PROXY no_proxy; do\n'
            '  printf "%s=%s\\n" "$var" "${!var:-}"\n'
            'done\n'
            'printf "ARGS=%s\\n" "$*"',
        )

    def _write_fake_systemctl(self, *, active: set[str]) -> None:
        active_pat = "|".join(sorted(active)) or "__none__"
        self._write_exe(
            "systemctl",
            'scope="system"\n'
            'args=()\n'
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            '    --user) scope="user" ;;\n'
            '    --quiet|-q) ;;\n'
            '    *) args+=("$arg") ;;\n'
            '  esac\n'
            'done\n'
            'verb="${args[0]:-}"\n'
            'unit="${args[1]:-}"\n'
            'key="${scope}:${unit}"\n'
            'case "$verb" in\n'
            f'  is-active) [[ "$key" =~ ^({active_pat})$ ]] && exit 0 || exit 3 ;;\n'
            '  *) exit 1 ;;\n'
            'esac',
        )

    def _run_zsh(
        self,
        body: str,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        script = f"{self.funcs}\n{body}\n"
        return subprocess.run(
            ["zsh", "-fc", script, "_", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    def _run_colab(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
        script_prefix: str = "",
        script_tail: str = "",
    ) -> subprocess.CompletedProcess[str]:
        body = f'{script_prefix}\ncolab "$@"\n{script_tail}'
        return self._run_zsh(body, *args, extra_env=extra_env)

    @staticmethod
    def _parse_kv(stdout: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
        return out

    @staticmethod
    def _bind_ephemeral() -> tuple[socket.socket, int]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(5)
        return sock, sock.getsockname()[1]

    @staticmethod
    def _closed_port() -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    def test_zshrc_syntax_is_valid(self) -> None:
        proc = subprocess.run(["zsh", "-n", str(ZSHRC_PATH)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_explicit_colab_proxy_url_http_and_https(self) -> None:
        sock, port = self._bind_ephemeral()
        try:
            for scheme in ("http", "https"):
                with self.subTest(scheme=scheme):
                    url = f"{scheme}://127.0.0.1:{port}"
                    proc = self._run_colab(
                        "connect",
                        "--gpu",
                        extra_env={"HOST": "bay-claw", "COLAB_PROXY_URL": url},
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    kv = self._parse_kv(proc.stdout)
                    self.assertEqual(kv["INVOKED"], "1")
                    self.assertEqual(kv["HTTP_PROXY"], url)
                    self.assertEqual(kv["HTTPS_PROXY"], url)
                    self.assertEqual(kv["ALL_PROXY"], url)
                    self.assertEqual(kv["http_proxy"], url)
                    self.assertEqual(kv["https_proxy"], url)
                    self.assertEqual(kv["all_proxy"], url)
                    self.assertEqual(kv["ARGS"], "connect --gpu")
        finally:
            sock.close()

    def test_userinfo_in_proxy_url_probes_host_and_port(self) -> None:
        sock, port = self._bind_ephemeral()
        try:
            url = f"http://user:p@ss@127.0.0.1:{port}/"
            proc = self._run_colab(extra_env={"COLAB_PROXY_URL": url})
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            kv = self._parse_kv(proc.stdout)
            self.assertEqual(kv["HTTPS_PROXY"], url)
        finally:
            sock.close()

    def test_non_http_schemes_rejected_without_invoking_colab(self) -> None:
        for bad_url in ("socks5h://127.0.0.1:1080", "socks5://100.64.0.32:1080", "ftp://127.0.0.1:21", "127.0.0.1:1087"):
            with self.subTest(url=bad_url):
                proc = self._run_colab(extra_env={"COLAB_PROXY_URL": bad_url})
                self.assertEqual(proc.returncode, 2)
                self.assertIn("websocket-client", proc.stderr)
                self.assertIn("HTTP CONNECT", proc.stderr)
                self.assertNotIn("INVOKED=1", proc.stdout)

    def test_invalid_proxy_endpoint_rejected_without_invoking_colab(self) -> None:
        for bad_url in ("http://:1087", "http://127.0.0.1:abc", "http://[::1]junk"):
            with self.subTest(url=bad_url):
                proc = self._run_colab(extra_env={"COLAB_PROXY_URL": bad_url})
                self.assertEqual(proc.returncode, 2)
                self.assertIn("invalid proxy endpoint", proc.stderr)
                self.assertNotIn("INVOKED=1", proc.stdout)

    def test_strict_proxy_fails_closed_when_unreachable(self) -> None:
        closed_port = self._closed_port()
        url = f"http://127.0.0.1:{closed_port}"
        proc = self._run_colab(extra_env={"COLAB_PROXY_URL": url})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unreachable", proc.stderr)
        self.assertIn(url, proc.stderr)
        self.assertNotIn("INVOKED=1", proc.stdout)

    def test_strict_proxy_opt_out_runs_direct_without_probing_or_injecting(self) -> None:
        closed_port = self._closed_port()
        proc = self._run_colab(
            "status",
            extra_env={
                "COLAB_STRICT_PROXY": "0",
                "COLAB_PROXY_URL": f"http://127.0.0.1:{closed_port}",
            },
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["INVOKED"], "1")
        self.assertEqual(kv["HTTP_PROXY"], "")
        self.assertEqual(kv["HTTPS_PROXY"], "")
        self.assertEqual(kv["ALL_PROXY"], "")
        self.assertEqual(kv["ARGS"], "status")

    def test_default_proxy_bay_claw_prefers_local_even_when_mesh_reachable(self) -> None:
        sock, port = self._bind_ephemeral()
        try:
            proc = self._run_zsh(
                "_colab_default_proxy",
                extra_env={
                    "HOST": "bay-claw",
                    "COLAB_MESH_PROXY_URL": f"http://127.0.0.1:{port}",
                },
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), "http://127.0.0.1:1087")

    def test_default_proxy_active_xray_prefers_local_even_when_mesh_reachable(self) -> None:
        self._write_fake_systemctl(active={"system:xray.service"})
        sock, port = self._bind_ephemeral()
        try:
            proc = self._run_zsh(
                "_colab_default_proxy",
                extra_env={
                    "HOST": "workstation",
                    "COLAB_MESH_PROXY_URL": f"http://127.0.0.1:{port}",
                },
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), "http://127.0.0.1:1087")

    def test_default_proxy_reachable_mesh_selected_on_archlinux_asus_nix_and_workstation(self) -> None:
        sock, port = self._bind_ephemeral()
        mesh_url = f"http://127.0.0.1:{port}"
        try:
            for host in ("archlinux", "asus-nix", "workstation"):
                with self.subTest(host=host):
                    proc = self._run_colab(
                        extra_env={
                            "HOST": host,
                            "COLAB_MESH_PROXY_URL": mesh_url,
                        },
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    kv = self._parse_kv(proc.stdout)
                    self.assertEqual(kv["HTTPS_PROXY"], mesh_url)
        finally:
            sock.close()

    def test_default_proxy_archlinux_and_asus_nix_stay_on_mesh_and_fail_closed_when_unreachable(self) -> None:
        closed_port = self._closed_port()
        mesh_url = f"http://127.0.0.1:{closed_port}"
        for host in ("archlinux", "asus-nix"):
            with self.subTest(host=host):
                proc_default = self._run_zsh(
                    "_colab_default_proxy",
                    extra_env={"HOST": host, "COLAB_MESH_PROXY_URL": mesh_url},
                )
                self.assertEqual(proc_default.returncode, 0, msg=proc_default.stderr)
                self.assertEqual(proc_default.stdout.strip(), mesh_url)

                proc_colab = self._run_colab(
                    extra_env={"HOST": host, "COLAB_MESH_PROXY_URL": mesh_url},
                )
                self.assertEqual(proc_colab.returncode, 2)
                self.assertIn(mesh_url, proc_colab.stderr)
                self.assertNotIn("INVOKED=1", proc_colab.stdout)

    def test_default_proxy_generic_host_falls_back_to_local_when_mesh_unreachable(self) -> None:
        closed_port = self._closed_port()
        proc = self._run_zsh(
            "_colab_default_proxy",
            extra_env={
                "HOST": "workstation",
                "COLAB_MESH_PROXY_URL": f"http://127.0.0.1:{closed_port}",
            },
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), "http://127.0.0.1:1087")

    def test_no_proxy_merges_and_does_not_leak_to_outer_shell(self) -> None:
        sock, port = self._bind_ephemeral()
        url = f"http://127.0.0.1:{port}"
        try:
            proc = self._run_colab(
                extra_env={
                    "COLAB_PROXY_URL": url,
                    "NO_PROXY": "git.butakov.su, 100.64.0.0/10",
                    "no_proxy": ".internal,localhost",
                },
                script_tail=(
                    'printf "PARENT_HTTP=%s\\n" "${HTTP_PROXY:-}"\n'
                    'printf "PARENT_HTTPS=%s\\n" "${HTTPS_PROXY:-}"\n'
                    'printf "PARENT_ALL=%s\\n" "${ALL_PROXY:-}"\n'
                    'printf "PARENT_NO_PROXY=%s\\n" "${NO_PROXY:-}"\n'
                ),
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["PARENT_HTTP"], "")
        self.assertEqual(kv["PARENT_HTTPS"], "")
        self.assertEqual(kv["PARENT_ALL"], "")
        self.assertEqual(kv["PARENT_NO_PROXY"], "git.butakov.su, 100.64.0.0/10")
        self.assertEqual(kv["NO_PROXY"], kv["no_proxy"])
        entries = kv["NO_PROXY"].split(",")
        for expected in (
            "localhost",
            "127.0.0.1",
            "::1",
            "127.0.0.0/8",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "100.64.0.0/10",
            ".local",
            ".mesh.internal",
            "git.butakov.su",
            ".internal",
        ):
            self.assertIn(expected, entries)
        self.assertEqual(len(entries), len(set(entries)))

    def test_zshrc_local_override_applies_to_colab(self) -> None:
        sock, port = self._bind_ephemeral()
        url = f"http://127.0.0.1:{port}"
        zshrc_local = self.root / ".zshrc.local"
        zshrc_local.write_text(f"COLAB_PROXY_URL='{url}'\n", encoding="utf-8")
        try:
            proc = self._run_colab(
                extra_env={"HOST": "bay-claw"},
                script_prefix='[[ -r ~/.zshrc.local ]] && source ~/.zshrc.local',
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["HTTPS_PROXY"], url)


if __name__ == "__main__":
    unittest.main()
