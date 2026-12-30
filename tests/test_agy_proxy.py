#!/usr/bin/env python3
"""Unit tests for agy/.gemini/antigravity-cli/agy_proxy.py and factory integration."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AGY_PROXY_PATH = REPO_ROOT / "agy" / ".gemini" / "antigravity-cli" / "agy_proxy.py"
FACTORY_CFG = REPO_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

_spec = importlib.util.spec_from_file_location("agy_proxy", AGY_PROXY_PATH)
assert _spec is not None and _spec.loader is not None
agy_proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agy_proxy)


class AgyProxyTests(unittest.TestCase):
    def test_zshrc_local_parsing_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc = root / ".zshrc.local"
            rc.write_text(
                "# comment\n"
                "ATUIN_SYNC_ADDRESS='http://100.64.0.16:8888'\n"
                "AGY_PROXY_URL='socks5://100.64.0.32:1080'\n",
                encoding="utf-8",
            )
            rc.chmod(0o600)
            self.assertEqual(
                agy_proxy.read_zshrc_local_var("AGY_PROXY_URL", path=rc),
                "socks5://100.64.0.32:1080",
            )
            self.assertEqual(
                agy_proxy.resolve_agy_proxy_url({"HOST": "bay-claw"}, zshrc_local_path=rc),
                "socks5h://100.64.0.32:1080",
            )

            rc.chmod(0o664)
            self.assertEqual(agy_proxy.read_zshrc_local_var("AGY_PROXY_URL", path=rc), "")

            link = root / ".zshrc.link"
            os.symlink(rc, link)
            self.assertEqual(agy_proxy.read_zshrc_local_var("AGY_PROXY_URL", path=link), "")

    def test_host_and_service_resolution(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        open_port = sock.getsockname()[1]

        closed_sock = socket.socket()
        closed_sock.bind(("127.0.0.1", 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()

        try:
            with mock.patch.object(agy_proxy, "_systemctl_check", return_value=False):
                self.assertEqual(agy_proxy.DEFAULT_MESH_PROXY_URL, "socks5h://100.64.0.16:1080")
                with mock.patch.object(agy_proxy, "_tcp_reachable", return_value=False):
                    self.assertEqual(
                        agy_proxy.resolve_agy_proxy_url(
                            {"HOST": "archlinux"},
                            zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                        ),
                        "socks5h://100.64.0.16:1080",
                    )
                    self.assertEqual(
                        agy_proxy.resolve_agy_proxy_url(
                            {"HOST": "asus-nix"},
                            zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                        ),
                        "socks5h://100.64.0.16:1080",
                    )
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "bay-claw", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{open_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    "socks5h://127.0.0.1:1080",
                )
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "archlinux", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{open_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    f"socks5h://127.0.0.1:{open_port}",
                )
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "archlinux", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    f"socks5h://127.0.0.1:{closed_port}",
                )
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "asus-nix", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    f"socks5h://127.0.0.1:{closed_port}",
                )
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "workstation", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    "socks5h://127.0.0.1:1080",
                )

            with mock.patch.object(
                agy_proxy,
                "_systemctl_check",
                side_effect=lambda verb, unit, user=False: unit == "xray.service",
            ):
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "workstation", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{open_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    "socks5h://127.0.0.1:1080",
                )

            with mock.patch.object(
                agy_proxy,
                "_systemctl_check",
                side_effect=lambda verb, unit, user=False: user and unit == "k8s-tunnel.service",
            ):
                self.assertEqual(
                    agy_proxy.resolve_agy_proxy_url(
                        {"HOST": "workstation", "AGY_MESH_PROXY_URL": f"socks5h://127.0.0.1:{closed_port}"},
                        zshrc_local_path=Path("/nonexistent/.zshrc.local"),
                    ),
                    f"socks5h://127.0.0.1:{closed_port}",
                )
        finally:
            sock.close()

    def test_cli_json_and_invalid_scheme_exit_code(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-S", str(AGY_PROXY_PATH), "--json"],
            env={
                "PATH": os.environ.get("PATH", ""),
                "AGY_PROXY_URL": "socks5://100.64.0.32:1080",
                "NO_PROXY": "git.butakov.su",
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["HTTPS_PROXY"], "socks5h://100.64.0.32:1080")
        self.assertEqual(payload["all_proxy"], "socks5h://100.64.0.32:1080")
        self.assertIn("100.64.0.0/10", payload["NO_PROXY"].split(","))
        self.assertIn("git.butakov.su", payload["NO_PROXY"].split(","))

        bad = subprocess.run(
            [sys.executable, "-S", str(AGY_PROXY_PATH), "--json"],
            env={"PATH": os.environ.get("PATH", ""), "AGY_PROXY_URL": "http://127.0.0.1:8080"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("must be a socks5:// or socks5h:// URL", bad.stderr)

    def test_factory_artifacts_and_skills_eval_apply_proxy_env(self) -> None:
        from lib.artifacts import _cleanup_audit_env
        from lib.skills_eval import AgyHeadlessEvalAdapter

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc = root / ".zshrc.local"
            rc.write_text("AGY_PROXY_URL='socks5h://100.64.0.32:1080'\n", encoding="utf-8")
            rc.chmod(0o600)
            iso_home = root / "iso-home"
            ws = root / "ws"
            ws.mkdir()

            with (
                mock.patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": str(root)}, clear=True),
                mock.patch("lib.artifacts.read_secure_env_key", return_value=""),
            ):
                audit_env = _cleanup_audit_env(env_path=root / "missing.env")
                self.assertEqual(audit_env["HTTPS_PROXY"], "socks5h://100.64.0.32:1080")
                self.assertEqual(audit_env["ALL_PROXY"], "socks5h://100.64.0.32:1080")
                self.assertIn("100.64.0.0/10", audit_env["NO_PROXY"].split(","))

                captured: dict[str, str] = {}

                def fake_runner(cmd, *, cwd, env, capture_output, text, timeout, check):
                    captured.update(env)
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"event": "result", "result": {"response": "ok"}}),
                        stderr="",
                    )

                adapter = AgyHeadlessEvalAdapter(runner=fake_runner)
                res = adapter.run_prompt(
                    prompt="hi",
                    model="gemini-helium-xhigh",
                    effort="high",
                    home_dir=iso_home,
                    workspace_dir=ws,
                    skill_index_by_realpath={},
                )
                self.assertEqual(res["status"], "ok")
                self.assertEqual(captured["HOME"], str(iso_home))
                self.assertEqual(captured["HTTPS_PROXY"], "socks5h://100.64.0.32:1080")
                self.assertIn("100.64.0.0/10", captured["NO_PROXY"].split(","))


if __name__ == "__main__":
    unittest.main()
