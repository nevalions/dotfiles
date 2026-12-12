#!/usr/bin/env python3
"""Unit tests for the shared agy proxy wrapper in zshrc/.zshrc."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
ZSHRC_PATH = REPO_ROOT / "zshrc" / ".zshrc"


def _extract_agy_functions() -> str:
    text = ZSHRC_PATH.read_text(encoding="utf-8")
    start = text.index("_agy_default_proxy() {")
    end = text.index("\n# opencode wrapper", start)
    return text[start:end]


class ZshrcAgyProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.funcs = _extract_agy_functions()
        self.env = {
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.root),
        }
        self._write_fake_agy()
        self._write_fake_systemctl(active=set(), enabled=set())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_exe(self, name: str, body: str) -> Path:
        path = self.bin_dir / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def _write_fake_agy(self) -> None:
        self._write_exe(
            "agy",
            'for var in HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy NO_PROXY no_proxy; do\n'
            '  printf "%s=%s\\n" "$var" "${!var:-}"\n'
            'done\n'
            'printf "ARGS=%s\\n" "$*"',
        )

    def _write_fake_systemctl(self, *, active: set[str], enabled: set[str]) -> None:
        active_pat = "|".join(sorted(active)) or "__none__"
        enabled_pat = "|".join(sorted(enabled)) or "__none__"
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
            f'  is-enabled) [[ "$key" =~ ^({enabled_pat})$ ]] && exit 0 || exit 1 ;;\n'
            '  *) exit 1 ;;\n'
            'esac',
        )

    def _run_agy(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
        script_tail: str = "",
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        script = f"{self.funcs}\nagy \"$@\"\n{script_tail}"
        return subprocess.run(
            ["zsh", "-fc", script, "_", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    @staticmethod
    def _parse_kv(stdout: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
        return out

    def test_zshrc_syntax_is_valid(self) -> None:
        proc = subprocess.run(["zsh", "-n", str(ZSHRC_PATH)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_explicit_agy_proxy_url_overrides_and_upgrades_socks5(self) -> None:
        proc = self._run_agy(
            "models",
            extra_env={"HOST": "bay-claw", "AGY_PROXY_URL": "socks5://100.64.0.99:1080"},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["HTTPS_PROXY"], "socks5h://100.64.0.99:1080")
        self.assertEqual(kv["ALL_PROXY"], "socks5h://100.64.0.99:1080")
        self.assertEqual(kv["all_proxy"], "socks5h://100.64.0.99:1080")
        self.assertEqual(kv["ARGS"], "models")

    def test_invalid_agy_proxy_url_rejected(self) -> None:
        proc = self._run_agy(extra_env={"AGY_PROXY_URL": "http://127.0.0.1:8080"})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("must be a socks5:// or socks5h:// URL", proc.stderr)

    def test_bay_claw_uses_local_proxy_even_when_mesh_reachable(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            proc = self._run_agy(
                extra_env={
                    "HOST": "bay-claw",
                    "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{port}",
                },
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["HTTPS_PROXY"], "socks5h://127.0.0.1:1080")

    def test_active_xray_uses_local_proxy(self) -> None:
        self._write_fake_systemctl(active={"system:xray.service"}, enabled=set())
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            proc = self._run_agy(
                extra_env={
                    "HOST": "workstation",
                    "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{port}",
                },
            )
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["HTTPS_PROXY"], "socks5h://127.0.0.1:1080")

    def test_reachable_mesh_proxy_selected_on_archlinux_and_workstation(self) -> None:
        self._write_fake_systemctl(active={"system:k8s-tunnel.service"}, enabled={"system:k8s-tunnel.service"})
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            for host in ("archlinux", "workstation"):
                with self.subTest(host=host):
                    proc = self._run_agy(
                        extra_env={
                            "HOST": host,
                            "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{port}",
                        },
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    kv = self._parse_kv(proc.stdout)
                    self.assertEqual(kv["HTTPS_PROXY"], f"socks5h://127.0.0.1:{port}")
        finally:
            sock.close()

    def test_archlinux_or_k8s_tunnel_avoids_127_fallback_when_mesh_unreachable(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        self._write_fake_systemctl(active=set(), enabled=set())
        proc_arch = self._run_agy(
            extra_env={
                "HOST": "archlinux",
                "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}",
            },
        )
        self.assertEqual(proc_arch.returncode, 0, msg=proc_arch.stderr)
        self.assertEqual(self._parse_kv(proc_arch.stdout)["HTTPS_PROXY"], f"socks5h://127.0.0.1:{closed_port}")

        self._write_fake_systemctl(active=set(), enabled={"user:k8s-tunnel.service"})
        proc_k8s = self._run_agy(
            extra_env={
                "HOST": "workstation",
                "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}",
            },
        )
        self.assertEqual(proc_k8s.returncode, 0, msg=proc_k8s.stderr)
        self.assertEqual(self._parse_kv(proc_k8s.stdout)["HTTPS_PROXY"], f"socks5h://127.0.0.1:{closed_port}")

    def test_generic_host_falls_back_to_local_when_mesh_unreachable(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        proc = self._run_agy(
            extra_env={
                "HOST": "workstation",
                "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}",
            },
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(self._parse_kv(proc.stdout)["HTTPS_PROXY"], "socks5h://127.0.0.1:1080")

    def test_no_proxy_includes_tailnet_rfc1918_and_merges_existing_without_leaking(self) -> None:
        proc = self._run_agy(
            extra_env={
                "HOST": "bay-claw",
                "NO_PROXY": "git.butakov.su, 100.64.0.0/10",
                "no_proxy": ".internal,localhost",
            },
            script_tail='printf "PARENT_HTTPS=%s\\n" "${HTTPS_PROXY:-}"\n',
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        kv = self._parse_kv(proc.stdout)
        self.assertEqual(kv["PARENT_HTTPS"], "")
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
            "git.butakov.su",
            ".internal",
        ):
            self.assertIn(expected, entries)
        self.assertEqual(len(entries), len(set(entries)))


if __name__ == "__main__":
    unittest.main()
