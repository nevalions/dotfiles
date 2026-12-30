#!/usr/bin/env python3
"""Unit tests for factory-ctl repo-init wrapper, allowlists, and prompts."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types
from typing import Any
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FACTORY_DIR = ROOT / "factory/.config/factory"
FACTORY_CTL_PATH = ROOT / "factory/.local/bin/factory-ctl"
PERMISSIONS_PATH = FACTORY_DIR / "permissions.json"
CEO_PROMPT_PATH = FACTORY_DIR / "prompts/ceo.md"
PROACTIVE_PROMPT_PATH = FACTORY_DIR / "prompts/proactive.md"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.controller import CEO_HARD_DENY, FactoryController  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402


def _load_factory_ctl_module() -> Any:
    loader = importlib.machinery.SourceFileLoader(
        "factory_ctl_repo_init_test",
        str(FACTORY_CTL_PATH),
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestFactoryRepoInit(unittest.TestCase):
    def setUp(self) -> None:
        self.ctl_mod = _load_factory_ctl_module()

    def test_parser_defaults_and_flags(self) -> None:
        parser = self.ctl_mod.build_parser()
        args = parser.parse_args(["repo-init", "my-app"])
        self.assertEqual(args.cmd, "repo-init")
        self.assertEqual(args.name, "my-app")
        self.assertEqual(args.owner, "nevalions")
        self.assertIsNone(args.repo_dir)
        self.assertTrue(args.private)
        self.assertIsNone(args.token_file)
        self.assertEqual(args.default_branch, "main")
        self.assertFalse(args.dry_run)
        self.assertFalse(args.json)

        args2 = parser.parse_args(
            [
                "repo-init",
                "wine-quota",
                "--owner",
                "custom-org",
                "--repo-dir",
                "/tmp/custom-wine-quota",
                "--no-private",
                "--token-file",
                "/tmp/tok",
                "--default-branch",
                "trunk",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(args2.owner, "custom-org")
        self.assertEqual(args2.repo_dir, "/tmp/custom-wine-quota")
        self.assertFalse(args2.private)
        self.assertEqual(args2.token_file, "/tmp/tok")
        self.assertEqual(args2.default_branch, "trunk")
        self.assertTrue(args2.dry_run)
        self.assertTrue(args2.json)

    def test_invalid_slugs_rejected(self) -> None:
        for bad_name, bad_owner in (
            ("../evil", "nevalions"),
            (".", "nevalions"),
            ("..", "nevalions"),
            ("bad/name", "nevalions"),
            ("bad name", "nevalions"),
            ("good-name", "../org"),
            ("good-name", "org;id"),
        ):
            with self.subTest(name=bad_name, owner=bad_owner):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = self.ctl_mod.main(
                        ["repo-init", bad_name, "--owner", bad_owner, "--dry-run", "--json"]
                    )
                self.assertEqual(rc, 1)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["stage"], "validate")

    def test_dry_run_json_end_to_end_makes_zero_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            target_dir = tmp / "standalone-demo"
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(
                    self.ctl_mod,
                    "_load_honcho_mcp_module",
                    side_effect=AssertionError("honcho must not be called in dry-run"),
                ),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    [
                        "repo-init",
                        "standalone-demo",
                        "--repo-dir",
                        str(target_dir),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertFalse(target_dir.exists())
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["name"], "standalone-demo")
            self.assertEqual(payload["owner"], "nevalions")
            self.assertEqual(payload["repo_dir"], str(target_dir.resolve()))
            self.assertTrue(payload["repo_init"]["dry_run"])
            self.assertTrue(payload["honcho"]["dry_run"])
            self.assertTrue(payload["git_commit"]["dry_run"])
            self.assertTrue(payload["git_push"]["dry_run"])
            self.assertTrue(payload["bd_dolt_push"]["dry_run"])

    def test_happy_path_runs_all_stages_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "wine-quota"
            repo_dir.mkdir()
            calls: list[tuple[list[str], dict[str, Any]]] = []
            honcho_calls: list[str] = []

            def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append((list(cmd), dict(kwargs)))
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {
                                "dry_run": False,
                                "forgejo": {"created": True, "exists": True, "full_name": "nevalions/wine-quota"},
                            }
                        ),
                        stderr="",
                    )
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="no HEAD")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
                if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
                    return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef1234\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            fake_honcho = types.SimpleNamespace(
                provision_peer=lambda peer: (
                    honcho_calls.append(peer)
                    or {"peer_id": peer, "workspace_id": "ws-test", "card_count": 0}
                )
            )
            buf = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    [
                        "repo-init",
                        "wine-quota",
                        "--repo-dir",
                        str(repo_dir),
                        "--token-file",
                        "/tmp/custom-tok",
                        "--json",
                    ]
                )

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(honcho_calls, ["wine-quota"])
            self.assertEqual(payload["git_commit"]["commit_sha"], "deadbeef1234")
            self.assertTrue(payload["git_push"]["ok"])
            self.assertTrue(payload["bd_dolt_push"]["ok"])

            self.assertEqual(calls[0][0][0], sys.executable)
            self.assertIn("--token-file", calls[0][0])
            self.assertIn("/tmp/custom-tok", calls[0][0])
            self.assertIn("--create-remote", calls[0][0])
            self.assertIn("--init-beads", calls[0][0])

            push_call = next(c for c in calls if c[0][:3] == ["git", "push", "-u"])
            self.assertEqual(push_call[0], ["git", "push", "-u", "origin", "main"])
            self.assertEqual(push_call[1]["env"]["BEADS_SKIP_PUSH"], "1")

            dolt_call = next(c for c in calls if c[0][:3] == ["bd", "dolt", "push"])
            self.assertEqual(dolt_call[0], ["bd", "dolt", "push"])

    def test_existing_repo_does_not_commit_unrelated_dirty_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "existing-repo"
            repo_dir.mkdir()
            (repo_dir / ".gitignore").write_text(".dolt/\n", encoding="utf-8")
            (repo_dir / "CLAUDE.md").write_text("# CLAUDE\n", encoding="utf-8")
            (repo_dir / "unrelated.txt").write_text("dirty\n", encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="abc123\n", stderr="")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            fake_honcho = types.SimpleNamespace(
                provision_peer=lambda peer: {"peer_id": peer, "workspace_id": "ws", "card_count": 0}
            )
            buf = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    ["repo-init", "existing-repo", "--repo-dir", str(repo_dir), "--json"]
                )

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["git_commit"]["committed"])
            self.assertEqual(payload["git_commit"]["reason"], "already_clean")
            add_calls = [c for c in calls if c[:2] == ["git", "add"]]
            self.assertEqual(add_calls, [["git", "add", "--", ".gitignore", "CLAUDE.md"]])
            self.assertFalse(any(c[:2] == ["git", "commit"] for c in calls))

    def test_repo_init_403_stops_before_honcho_and_git_and_never_leaks_token(self) -> None:
        secret = "tok-never-leak-55555"
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "Forgejo POST https://git.butakov.su/api/v1/user/repos failed "
                            "(HTTP 403): token lacks required scope(s): [write:user]; "
                            "remediation: ~/.config/forgejo/token-repo-admin or --token-file"
                        ),
                    }
                ),
                stderr="",
            )

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "wine-quota"
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(
                    self.ctl_mod,
                    "_load_honcho_mcp_module",
                    side_effect=AssertionError("honcho must not run after repo-init 403"),
                ),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    ["repo-init", "wine-quota", "--repo-dir", str(repo_dir), "--json"]
                )

        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertNotIn(secret, out)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["stage"], "repo_init")
        self.assertIn("write:user", payload["error"])
        self.assertEqual(len(calls), 1)

    def test_remote_on_node_forwarding_uses_long_timeout(self) -> None:
        captured: dict[str, Any] = {}

        def fake_remote(machine: str, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured["machine"] = machine
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(self.ctl_mod, "run_remote_factory_ctl", side_effect=fake_remote):
            rc = self.ctl_mod.main(
                ["--on", "archlinux", "repo-init", "wine-quota", "--dry-run", "--json"]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(captured["machine"], "archlinux")
        self.assertEqual(
            captured["argv"],
            ["repo-init", "wine-quota", "--dry-run", "--json"],
        )
        self.assertEqual(captured["kwargs"]["timeout_s"], 150.0)

    def test_permissions_controller_and_prompts_parity(self) -> None:
        perms = json.loads(PERMISSIONS_PATH.read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl repo-init)", ceo_allow)

        factory_ctl_regex_rules = [
            rule for rule in ceo_allow if rule.startswith("command(regex:^factory-ctl(")
        ]
        self.assertEqual(len(factory_ctl_regex_rules), 1)
        pattern = factory_ctl_regex_rules[0].removeprefix("command(regex:").removesuffix(")")
        compiled = re.compile(pattern)

        self.assertIsNotNone(compiled.match("factory-ctl --on archlinux repo-init wine-quota --dry-run --json"))
        self.assertIsNotNone(compiled.match("factory-ctl --on bay-claw repo-init demo --no-private"))
        for bad_cmd in (
            "factory-ctl --on archlinux repo-init wine-quota; rm -rf /",
            "factory-ctl --on archlinux repo-init wine-quota && id",
            "factory-ctl --on archlinux repo-init wine-quota | cat",
            "factory-ctl --on archlinux repo-init $(whoami)",
        ):
            with self.subTest(cmd=bad_cmd):
                self.assertIsNone(compiled.match(bad_cmd))

        with tempfile.TemporaryDirectory() as td:
            hq_dir = Path(td)
            ctrl = FactoryController(
                ledger=FactoryLedger(db_path=hq_dir / "state.db"),
                prompts_dir=FACTORY_DIR / "prompts",
                dry_run=True,
            )
            ceo_settings = json.loads(ctrl._write_ceo_settings(hq_dir).read_text(encoding="utf-8"))
            proactive_settings = json.loads(
                ctrl._write_proactive_settings(hq_dir).read_text(encoding="utf-8")
            )

            for name, settings in (("ceo", ceo_settings), ("proactive", proactive_settings)):
                with self.subTest(role=name):
                    allow = settings["permissions"]["allow"]
                    deny = settings["permissions"]["deny"]
                    self.assertIn("command(factory-ctl repo-init)", allow)
                    self.assertIn(factory_ctl_regex_rules[0], allow)
                    self.assertIn("command(python3)", deny)
                    self.assertIn("command(python)", deny)
                    for hard_rule in CEO_HARD_DENY:
                        self.assertIn(hard_rule, deny)

        self.assertIn("repo-init", CEO_PROMPT_PATH.read_text(encoding="utf-8"))
        self.assertIn("repo-init", PROACTIVE_PROMPT_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
