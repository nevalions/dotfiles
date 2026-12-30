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

from lib.controller import CEO_HARD_DENY, FactoryController, parse_decision_options  # noqa: E402
from lib.hq_snapshot import build_pending_decisions  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.repo_init_alerts import (  # noqa: E402
    REPO_INIT_ALERT_SOURCE,
    build_repo_init_blocked_alert,
    classify_repo_init_blocker,
    parse_repo_owner_and_name,
    scrub_repo_init_secrets,
)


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

    def _fake_herdr(self) -> types.SimpleNamespace:
        self.herdr_notifications: list[dict[str, Any]] = []
        return types.SimpleNamespace(
            notification_show=lambda title, body=None, sound=None: (
                self.herdr_notifications.append({"title": title, "body": body, "sound": sound})
                or {"ok": True}
            ),
            set_workspace_metadata=lambda *a, **kw: {"ok": True},
        )

    def test_parser_defaults_and_flags(self) -> None:
        parser = self.ctl_mod.build_parser()
        args = parser.parse_args(["repo-init", "my-app"])
        self.assertEqual(args.cmd, "repo-init")
        self.assertEqual(args.name, "my-app")
        self.assertEqual(args.owner, "nevalions")
        self.assertIsNone(args.repo_dir)
        self.assertTrue(args.private)
        self.assertIsNone(args.token_file)
        self.assertEqual(args.issue, "")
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
                "--issue",
                "nf-2zx",
                "--default-branch",
                "trunk",
                "--no-onboard",
                "--subdomain",
                "wine",
                "--repo-init-config",
                "/tmp/repo-init.json",
                "--dry-run",
                "--json",
            ]
        )
        self.assertEqual(args2.owner, "custom-org")
        self.assertEqual(args2.repo_dir, "/tmp/custom-wine-quota")
        self.assertFalse(args2.private)
        self.assertEqual(args2.token_file, "/tmp/tok")
        self.assertEqual(args2.issue, "nf-2zx")
        self.assertEqual(args2.default_branch, "trunk")
        self.assertFalse(args2.onboard)
        self.assertEqual(args2.subdomain, "wine")
        self.assertEqual(args2.repo_init_config, "/tmp/repo-init.json")
        self.assertTrue(args2.dry_run)
        self.assertTrue(args2.json)
        self.assertIsNone(args.onboard)
        self.assertIsNone(args.subdomain)
        self.assertIsNone(args.repo_init_config)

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
            db_path = tmp / "state.db"
            target_dir = tmp / "standalone-demo"
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(
                    self.ctl_mod,
                    "_make_herdr_client",
                    side_effect=AssertionError("herdr must not be called in dry-run"),
                ),
                mock.patch.object(
                    self.ctl_mod,
                    "_load_honcho_mcp_module",
                    side_effect=AssertionError("honcho must not be called in dry-run"),
                ),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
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
            self.assertFalse(db_path.exists())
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
            self.assertTrue(payload["onboarding"]["enabled"])
            self.assertTrue(payload["onboarding"]["dry_run"])
            self.assertEqual(payload["onboarding"]["fqdn"], "standalone-demo.butakov.su")
            self.assertEqual(
                [t["target"] for t in payload["onboarding"]["targets"]],
                ["ci-images", "ansible", "kube-lvl47", "new-repo"],
            )

    def test_happy_path_runs_all_stages_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "wine-quota"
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
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=self._fake_herdr()),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "wine-quota",
                        "--repo-dir",
                        str(repo_dir),
                        "--token-file",
                        "/tmp/custom-tok",
                        "--no-onboard",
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
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "existing-repo"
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
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=self._fake_herdr()),
                contextlib.redirect_stdout(buf),
            ):
                rc = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "existing-repo",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--json",
                    ]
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

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state.db"
            tok_file = tmp / "token-repo-admin"
            tok_file.write_text(secret + "\n", encoding="utf-8")
            repo_dir = tmp / "wine-quota"

            def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error_code": "forgejo_scope_error",
                            "http_status": 403,
                            "required_scopes": ["write:user"],
                            "error": (
                                "Forgejo POST https://user:" + secret + "@git.butakov.su/api/v1/user/repos failed "
                                "(HTTP 403): token lacks required scope(s): [write:user]; "
                                f"Authorization: token {secret}; access_token={secret}; "
                                "remediation: ~/.config/forgejo/token-repo-admin or --token-file"
                            ),
                        }
                    ),
                    stderr="",
                )

            buf1 = io.StringIO()
            buf2 = io.StringIO()
            fake_herdr = self._fake_herdr()
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(
                    self.ctl_mod,
                    "_load_honcho_mcp_module",
                    side_effect=AssertionError("honcho must not run after repo-init 403"),
                ),
            ):
                with contextlib.redirect_stdout(buf1):
                    rc1 = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "wine-quota",
                            "--repo-dir",
                            str(repo_dir),
                            "--token-file",
                            str(tok_file),
                            "--issue",
                            "nf-2zx",
                            "--json",
                        ]
                    )
                with contextlib.redirect_stdout(buf2):
                    rc2 = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "wine-quota",
                            "--repo-dir",
                            str(repo_dir),
                            "--token-file",
                            str(tok_file),
                            "--issue",
                            "nf-2zx",
                            "--json",
                        ]
                    )

            self.assertEqual(rc1, 1)
            self.assertEqual(rc2, 1)
            out1 = buf1.getvalue()
            out2 = buf2.getvalue()
            self.assertNotIn(secret, out1)
            self.assertNotIn(secret, out2)
            payload1 = json.loads(out1)
            payload2 = json.loads(out2)
            self.assertFalse(payload1["ok"])
            self.assertEqual(payload1["stage"], "repo_init")
            self.assertIn("write:user", payload1["error"])
            self.assertIn("~/.config/forgejo/token-repo-admin", payload1["error"])
            self.assertIn("--token-file", payload1["error"])
            self.assertEqual(len(calls), 2)

            self.assertEqual(payload1["alert"]["source"], REPO_INIT_ALERT_SOURCE)
            self.assertEqual(payload1["alert"]["dedupe_key"], "repo-init:nevalions/wine-quota")
            self.assertTrue(payload1["alert"]["created"])
            self.assertFalse(payload2["alert"]["created"])
            self.assertEqual(payload1["alert"]["alert_id"], payload2["alert"]["alert_id"])
            self.assertEqual(payload1["alert"]["repo_url"], "https://git.butakov.su/nevalions/wine-quota")

            ledger = FactoryLedger(db_path=db_path)
            open_alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(open_alerts), 1)
            alert = open_alerts[0]
            self.assertEqual(alert.source, REPO_INIT_ALERT_SOURCE)
            self.assertEqual(alert.dedupe_key, "repo-init:nevalions/wine-quota")
            self.assertEqual(alert.issue_id, "nf-2zx")
            self.assertEqual(alert.repo, "wine-quota")
            self.assertNotIn(secret, alert.body or "")
            self.assertNotIn(secret, alert.title)
            self.assertIn("https://git.butakov.su/nevalions/wine-quota", alert.body or "")
            self.assertIn("https://git.butakov.su/repo/create", alert.body or "")
            self.assertIn("~/.config/forgejo/token-repo-admin", alert.body or "")
            self.assertIn("write:user", alert.body or "")
            self.assertGreaterEqual(len(parse_decision_options(alert.body)), 2)

            decisions = build_pending_decisions(
                alerts=open_alerts,
                lanes=[],
                decision_readiness_fn=lambda **_kw: {"action": "route_to_proactive"},
            )
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0]["kind"], "alert")
            self.assertEqual(decisions[0]["source"], REPO_INIT_ALERT_SOURCE)
            self.assertEqual(decisions[0]["target_agent"], "ceo")
            self.assertEqual(decisions[0]["recommended_key"], "1")
            self.assertGreaterEqual(len(decisions[0]["options"]), 2)

            for notif in self.herdr_notifications:
                self.assertNotIn(secret, notif["title"])
                self.assertNotIn(secret, notif["body"] or "")

    def test_repo_init_org_403_and_missing_remote_and_auto_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state.db"
            repo_dir = tmp / "org-app"
            repo_dir.mkdir()
            fake_herdr = self._fake_herdr()

            def fail_org_403(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error": (
                                "Forgejo POST https://git.butakov.su/api/v1/orgs/myorg/repos failed "
                                "(pre-flight scope check): token lacks required scope(s): [write:organization]"
                            ),
                        }
                    ),
                    stderr="",
                )

            stderr_buf = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fail_org_403),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = self.ctl_mod.main(
                    ["--db", str(db_path), "repo-init", "org-app", "--owner", "myorg", "--repo-dir", str(repo_dir)]
                )
            self.assertEqual(rc, 1)
            self.assertIn("repo-init alert [repo_init_blocked]:", stderr_buf.getvalue())

            ledger = FactoryLedger(db_path=db_path)
            alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].dedupe_key, "repo-init:myorg/org-app")
            self.assertIn("write:organization", alerts[0].body or "")

            def fail_missing_token(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps(
                        {
                            "ok": False,
                            "error_code": "forgejo_token_missing",
                            "error": "Forgejo token file not found: checked ~/.config/forgejo/token-repo-admin",
                        }
                    ),
                    stderr="",
                )

            buf_tok = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fail_missing_token),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                contextlib.redirect_stdout(buf_tok),
            ):
                rc_tok = self.ctl_mod.main(
                    ["--db", str(db_path), "repo-init", "org-app", "--owner", "myorg", "--repo-dir", str(repo_dir), "--json"]
                )
            self.assertEqual(rc_tok, 1)
            tok_payload = json.loads(buf_tok.getvalue())
            self.assertFalse(tok_payload["alert"]["created"])
            self.assertEqual(tok_payload["alert"]["reason_code"], "missing_remote_repo")

            def ok_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            fake_honcho = types.SimpleNamespace(
                provision_peer=lambda peer: {"peer_id": peer, "workspace_id": "ws", "card_count": 0}
            )
            buf_ok = io.StringIO()
            fake_home = tmp / "home"
            fake_home.mkdir()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                contextlib.redirect_stdout(buf_ok),
            ):
                rc_ok = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "org-app",
                        "--owner",
                        "myorg",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            ok_payload = json.loads(buf_ok.getvalue())
            self.assertEqual(ok_payload["resolved_alerts"], 1)
            self.assertEqual(ledger.list_alerts(open_only=True), [])
            all_alerts = ledger.list_alerts(open_only=False)
            self.assertEqual(all_alerts[0].status, "resolved")
            self.assertEqual(all_alerts[0].resolved_by, "repo_init_ok")

    def test_git_push_and_bd_dolt_push_missing_remote_emit_deduped_alert(self) -> None:
        secret = "tok-push-secret-99999"
        for failing_stage, err_text in (
            ("git_push", f"fatal: repository 'https://u:{secret}@git.butakov.su/nevalions/push-demo.git/' not found"),
            ("bd_dolt_push", f"fatal: 'origin' does not appear to be a git repository Authorization: Bearer {secret}"),
        ):
            with self.subTest(stage=failing_stage), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                db_path = tmp / "state.db"
                repo_dir = tmp / "push-demo"
                repo_dir.mkdir()

                def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                    if cmd and cmd[0] == sys.executable:
                        return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                    if cmd[:3] == ["git", "rev-parse", "--verify"]:
                        return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")
                    if cmd[:3] == ["git", "diff", "--cached"]:
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                    if cmd[:2] == ["git", "push"] and failing_stage == "git_push":
                        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr=err_text)
                    if cmd[:3] == ["bd", "dolt", "push"] and failing_stage == "bd_dolt_push":
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_text)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                fake_honcho = types.SimpleNamespace(
                    provision_peer=lambda peer: {"peer_id": peer, "workspace_id": "ws", "card_count": 0}
                )
                buf = io.StringIO()
                with (
                    mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                    mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                    mock.patch.object(
                        self.ctl_mod,
                        "_make_herdr_client",
                        side_effect=RuntimeError("herdr unavailable"),
                    ),
                    contextlib.redirect_stdout(buf),
                ):
                    rc = self.ctl_mod.main(
                        ["--db", str(db_path), "repo-init", "push-demo", "--repo-dir", str(repo_dir), "--json"]
                    )
                self.assertEqual(rc, 1)
                out = buf.getvalue()
                self.assertNotIn(secret, out)
                payload = json.loads(out)
                self.assertEqual(payload["stage"], failing_stage)
                self.assertEqual(payload["alert"]["source"], REPO_INIT_ALERT_SOURCE)
                self.assertEqual(payload["alert"]["dedupe_key"], "repo-init:nevalions/push-demo")
                self.assertEqual(payload["alert"]["reason_code"], "missing_remote_repo")
                ledger = FactoryLedger(db_path=db_path)
                open_alerts = ledger.list_alerts(open_only=True)
                self.assertEqual(len(open_alerts), 1)
                self.assertNotIn(secret, open_alerts[0].body or "")

    def test_repo_init_alert_helpers(self) -> None:
        self.assertEqual(parse_repo_owner_and_name("wine-quota"), ("nevalions", "wine-quota"))
        self.assertEqual(parse_repo_owner_and_name("org/wine-quota"), ("org", "wine-quota"))
        self.assertIsNone(parse_repo_owner_and_name("../bad"))
        self.assertIsNone(parse_repo_owner_and_name("a/b/c"))
        self.assertIsNone(parse_repo_owner_and_name(""))
        scrubbed = scrub_repo_init_secrets(
            "api_key=sec1 forgejo_token: sec2 gitea_token=sec3 private_token: sec4 ~/.config/forgejo/token-repo-admin --token-file /tmp/t",
            ("sec1",),
        )
        self.assertNotIn("sec1", scrubbed)
        self.assertNotIn("sec2", scrubbed)
        self.assertNotIn("sec3", scrubbed)
        self.assertNotIn("sec4", scrubbed)
        self.assertIn("~/.config/forgejo/token-repo-admin", scrubbed)
        self.assertIn("--token-file", scrubbed)
        self.assertIsNone(classify_repo_init_blocker(stage="validate", error="Invalid slug"))
        self.assertEqual(
            classify_repo_init_blocker(stage="honcho_provision", error="HTTP 403 unauthorized"),
            {"reason_code": "honcho_provision_failed", "http_status": 403, "required_scopes": []},
        )
        self.assertEqual(
            classify_repo_init_blocker(stage="git_commit", error="nothing to commit"),
            {"reason_code": "git_commit_failed", "http_status": None, "required_scopes": []},
        )
        self.assertEqual(
            classify_repo_init_blocker(stage="onboard", error="ansible: dolt locked"),
            {"reason_code": "onboard_beads_failed", "http_status": None, "required_scopes": []},
        )
        self.assertEqual(
            classify_repo_init_blocker(stage="fleet_sync", error="worker1 failed"),
            {"reason_code": "fleet_sync_failed", "http_status": None, "required_scopes": []},
        )
        self.assertEqual(
            classify_repo_init_blocker(stage="proactive_register", error="bad json"),
            {"reason_code": "proactive_register_failed", "http_status": None, "required_scopes": []},
        )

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
        self.assertIsNotNone(
            compiled.match("factory-ctl --on bay-claw repo-init demo --no-onboard --subdomain mydemo --json")
        )
        self.assertIsNotNone(compiled.match("factory-ctl --on archlinux repo-init demo --onboard"))
        self.assertIsNotNone(
            compiled.match("factory-ctl --on bay-claw fleet clone-repo wine-quota --owner nevalions --json")
        )
        self.assertIsNotNone(
            compiled.match(
                "factory-ctl --on bay-claw repo-init demo --no-fleet-sync --no-proactive-register --json"
            )
        )
        for bad_cmd in (
            "factory-ctl --on archlinux repo-init wine-quota; rm -rf /",
            "factory-ctl --on archlinux repo-init wine-quota && id",
            "factory-ctl --on archlinux repo-init wine-quota | cat",
            "factory-ctl --on archlinux repo-init $(whoami)",
            "factory-ctl --on bay-claw fleet clone-repo wine-quota; id",
            "factory-ctl --on bay-claw fleet clone-repo wine-quota && id",
            "factory-ctl --on bay-claw fleet clone-repo wine-quota | cat",
            "factory-ctl --on bay-claw fleet clone-repo $(whoami)",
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
                    self.assertIn("command(factory-ctl fleet)", allow)
                    self.assertIn(factory_ctl_regex_rules[0], allow)
                    self.assertIn("command(python3)", deny)
                    self.assertIn("command(python)", deny)
                    for hard_rule in CEO_HARD_DENY:
                        self.assertIn(hard_rule, deny)

        ceo_text = CEO_PROMPT_PATH.read_text(encoding="utf-8")
        proactive_text = PROACTIVE_PROMPT_PATH.read_text(encoding="utf-8")
        skill_text = (ROOT / "codex-skills/.agents/skills/repo-init/SKILL.md").read_text(encoding="utf-8")
        for text in (ceo_text, proactive_text, skill_text):
            self.assertIn("repo-init", text)
            self.assertIn("repo_init_blocked", text)
            self.assertIn("repo-init:<owner>/<name>", text)
            self.assertIn("repo-init.json", text)
            self.assertIn("--no-onboard", text)
            self.assertIn("--no-fleet-sync", text)
            self.assertIn("--no-proactive-register", text)
            self.assertIn("fleet clone-repo", text)
            self.assertIn("--subdomain", text)
            self.assertIn("ci-images", text)
            self.assertIn("ansible", text)
            self.assertIn("kube-lvl47", text)
            self.assertIn("honcho_provision", text)
            self.assertIn("git_commit", text)
        for text in (ceo_text, proactive_text):
            self.assertIn("Thinker", text)
            self.assertIn("Niche Finder", text)

    def test_end_to_end_onboarding_idempotency_and_post_onboard_dolt_push(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "wine-quota"
            ci_dir = tmp / "ci-images"
            ans_dir = tmp / "ansible"
            kube_dir = tmp / "kube-lvl47"
            for d in (repo_dir, ci_dir, ans_dir, kube_dir):
                d.mkdir()
            cfg_path = tmp / "repo-init.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "auto_onboard": True,
                        "default_domain": "butakov.su",
                        "onboard_repos": {
                            "ci-images": str(ci_dir),
                            "ansible": str(ans_dir),
                            "kube-lvl47": str(kube_dir),
                        },
                    }
                ),
                encoding="utf-8",
            )
            store: dict[str, list[types.SimpleNamespace]] = {
                str(d.resolve()): [] for d in (repo_dir, ci_dir, ans_dir, kube_dir)
            }
            seq = {"n": 0}
            dolt_pushes: list[str] = []

            def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:3] == ["bd", "dolt", "push"]:
                    dolt_pushes.append(str(kwargs.get("cwd")))
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            def fake_list(path: Path) -> tuple[list[types.SimpleNamespace], str | None]:
                return (list(store[str(Path(path).resolve())]), None)

            def fake_create(path: Path, title: str, **kwargs: object) -> types.SimpleNamespace:
                seq["n"] += 1
                item = types.SimpleNamespace(
                    id=f"ob-{seq['n']}",
                    title=title,
                    status="open",
                    description=str(kwargs.get("description") or ""),
                )
                store[str(Path(path).resolve())].append(item)
                return item

            fake_honcho = types.SimpleNamespace(
                provision_peer=lambda peer: {"peer_id": peer, "workspace_id": "ws", "card_count": 0}
            )
            orig_run_onboard = self.ctl_mod.run_repo_init_onboarding

            def patched_onboard(**kw: Any) -> dict[str, Any]:
                return orig_run_onboard(**kw, list_open_fn=fake_list, create_bead_fn=fake_create)

            buf1 = io.StringIO()
            buf2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fake_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=fake_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=self._fake_herdr()),
                mock.patch.object(self.ctl_mod, "run_repo_init_onboarding", side_effect=patched_onboard),
            ):
                with contextlib.redirect_stdout(buf1):
                    rc1 = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "wine-quota",
                            "--repo-dir",
                            str(repo_dir),
                            "--repo-init-config",
                            str(cfg_path),
                            "--subdomain",
                            "wine",
                            "--json",
                        ]
                    )
                with contextlib.redirect_stdout(buf2):
                    rc2 = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "wine-quota",
                            "--repo-dir",
                            str(repo_dir),
                            "--repo-init-config",
                            str(cfg_path),
                            "--subdomain",
                            "wine",
                            "--json",
                        ]
                    )

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            p1 = json.loads(buf1.getvalue())
            p2 = json.loads(buf2.getvalue())
            self.assertEqual(p1["onboarding"]["created_count"], 4)
            self.assertEqual(p1["onboarding"]["fqdn"], "wine.butakov.su")
            self.assertTrue(p1["onboarding"]["new_repo_dolt_push"]["ok"])
            self.assertEqual(len(dolt_pushes), 3)
            self.assertEqual(p2["onboarding"]["created_count"], 0)
            self.assertEqual(p2["onboarding"]["existing_count"], 4)

    def test_opt_out_and_onboard_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "dotfiles"
            repo_dir.mkdir()
            cfg_path = tmp / "repo-init.json"
            cfg_path.write_text(json.dumps({"auto_onboard": False}), encoding="utf-8")

            buf_off = io.StringIO()
            buf_on = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(
                    self.ctl_mod,
                    "run_repo_init_onboarding",
                    wraps=self.ctl_mod.run_repo_init_onboarding,
                ) as spy_onboard,
            ):
                with contextlib.redirect_stdout(buf_off):
                    rc_off = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "dotfiles",
                            "--repo-dir",
                            str(repo_dir),
                            "--repo-init-config",
                            str(cfg_path),
                            "--dry-run",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_off, 0)
                self.assertEqual(spy_onboard.call_count, 0)
                p_off = json.loads(buf_off.getvalue())
                self.assertFalse(p_off["onboarding"]["enabled"])
                self.assertEqual(p_off["onboarding"]["reason"], "config_disabled")

                with contextlib.redirect_stdout(buf_on):
                    rc_on = self.ctl_mod.main(
                        [
                            "--db",
                            str(db_path),
                            "repo-init",
                            "dotfiles",
                            "--repo-dir",
                            str(repo_dir),
                            "--repo-init-config",
                            str(cfg_path),
                            "--onboard",
                            "--dry-run",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_on, 0)
                self.assertEqual(spy_onboard.call_count, 1)
                p_on = json.loads(buf_on.getvalue())
                self.assertTrue(p_on["onboarding"]["enabled"])

    def test_widened_failure_alerts_scrub_secrets_and_auto_resolve_on_retry(self) -> None:
        honcho_secret = "honcho-super-secret-777"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "alert-demo"
            ci_dir = tmp / "ci-images"
            ans_dir = tmp / "ansible"
            kube_dir = tmp / "kube-lvl47"
            for d in (repo_dir, ci_dir, ans_dir, kube_dir):
                d.mkdir()
            cfg_path = tmp / "repo-init.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "auto_onboard": True,
                        "onboard_repos": {
                            "ci-images": str(ci_dir),
                            "ansible": str(ans_dir),
                            "kube-lvl47": str(kube_dir),
                        },
                    }
                ),
                encoding="utf-8",
            )
            fake_herdr = self._fake_herdr()

            def ok_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            bad_honcho = types.SimpleNamespace(
                provision_peer=lambda _p: (_ for _ in ()).throw(
                    RuntimeError(f"Honcho HTTP 500 with HONCHO_API_KEY={honcho_secret}")
                )
            )
            buf_honcho = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home), "HONCHO_API_KEY": honcho_secret}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=bad_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                contextlib.redirect_stdout(buf_honcho),
            ):
                rc_h = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "alert-demo",
                        "--repo-dir",
                        str(repo_dir),
                        "--repo-init-config",
                        str(cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_h, 1)
            self.assertNotIn(honcho_secret, buf_honcho.getvalue())
            ph = json.loads(buf_honcho.getvalue())
            self.assertEqual(ph["stage"], "honcho_provision")
            self.assertEqual(ph["alert"]["reason_code"], "honcho_provision_failed")

            ledger = FactoryLedger(db_path=db_path)
            open_alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(open_alerts), 1)
            self.assertNotIn(honcho_secret, open_alerts[0].body or "")
            decisions = build_pending_decisions(
                alerts=open_alerts,
                lanes=[],
                decision_readiness_fn=lambda **_kw: {"action": "route_to_proactive"},
            )
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0]["source"], REPO_INIT_ALERT_SOURCE)

            def fail_commit(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd and cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"dry_run": false}', stderr="")
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="no HEAD")
                if cmd[:2] == ["git", "add"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="git lock held")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            ok_honcho = types.SimpleNamespace(
                provision_peer=lambda peer: {"peer_id": peer, "workspace_id": "ws", "card_count": 0}
            )
            buf_commit = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=fail_commit),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                contextlib.redirect_stdout(buf_commit),
            ):
                rc_c = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "alert-demo",
                        "--repo-dir",
                        str(repo_dir),
                        "--repo-init-config",
                        str(cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_c, 1)
            pc = json.loads(buf_commit.getvalue())
            self.assertEqual(pc["stage"], "git_commit")
            self.assertEqual(pc["alert"]["reason_code"], "git_commit_failed")
            self.assertFalse(pc["alert"]["created"])

            store: dict[str, list[types.SimpleNamespace]] = {
                str(d.resolve()): [] for d in (repo_dir, ci_dir, ans_dir, kube_dir)
            }
            seq = {"n": 0}
            fail_ansible = {"flag": True}
            orig_run_onboard = self.ctl_mod.run_repo_init_onboarding

            def fake_list(path: Path) -> tuple[list[types.SimpleNamespace], str | None]:
                if fail_ansible["flag"] and Path(path).resolve() == ans_dir.resolve():
                    return ([], "ansible dolt unavailable")
                return (list(store[str(Path(path).resolve())]), None)

            def fake_create(path: Path, title: str, **kwargs: object) -> types.SimpleNamespace:
                seq["n"] += 1
                item = types.SimpleNamespace(
                    id=f"rt-{seq['n']}",
                    title=title,
                    status="open",
                    description=str(kwargs.get("description") or ""),
                )
                store[str(Path(path).resolve())].append(item)
                return item

            def patched_onboard(**kw: Any) -> dict[str, Any]:
                return orig_run_onboard(**kw, list_open_fn=fake_list, create_bead_fn=fake_create)

            buf_ob_fail = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(self.ctl_mod, "run_repo_init_onboarding", side_effect=patched_onboard),
                contextlib.redirect_stdout(buf_ob_fail),
            ):
                rc_of = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "alert-demo",
                        "--repo-dir",
                        str(repo_dir),
                        "--repo-init-config",
                        str(cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_of, 1)
            pof = json.loads(buf_ob_fail.getvalue())
            self.assertEqual(pof["stage"], "onboard")
            self.assertEqual(pof["alert"]["reason_code"], "onboard_beads_failed")
            self.assertEqual(pof["onboarding"]["failed_targets"], ["ansible"])
            self.assertEqual(pof["onboarding"]["created_count"], 3)
            self.assertEqual(len(ledger.list_alerts(open_only=True)), 1)

            fail_ansible["flag"] = False
            buf_ob_ok = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(self.ctl_mod, "run_repo_init_onboarding", side_effect=patched_onboard),
                contextlib.redirect_stdout(buf_ob_ok),
            ):
                rc_ok = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "alert-demo",
                        "--repo-dir",
                        str(repo_dir),
                        "--repo-init-config",
                        str(cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            pok = json.loads(buf_ob_ok.getvalue())
            self.assertEqual(pok["onboarding"]["created_count"], 1)
            self.assertEqual(pok["onboarding"]["existing_count"], 3)
            self.assertEqual(pok["resolved_alerts"], 1)
            self.assertEqual(ledger.list_alerts(open_only=True), [])
            self.assertEqual(ledger.list_alerts(open_only=False)[0].resolved_by, "repo_init_ok")

    def test_repo_init_auto_fleet_sync_and_proactive_register(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            db_path = tmp / "state.db"
            repo_dir = tmp / "auto-app"
            repo_dir.mkdir()
            proactive_cfg_path = tmp / "proactive.json"
            proactive_cfg_path.write_text(
                json.dumps({"mode": "auto_spawn", "allow_repos": ["dotfiles"]}),
                encoding="utf-8",
            )
            secret = "tok_fleet_sync_secret_4422"
            token_file = tmp / "forgejo-token"
            token_file.write_text(secret + "\n", encoding="utf-8")
            fleet_calls: list[dict[str, Any]] = []

            def ok_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd[0] == sys.executable:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"ok": True, "remote_url": "ssh://git@git.butakov.su:2222/nevalions/auto-app.git"}),
                        stderr="",
                    )
                if cmd[:3] == ["git", "rev-parse", "--verify"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
                if cmd[:3] == ["git", "diff", "--cached"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            ok_honcho = types.SimpleNamespace(provision_peer=lambda _name: {"ok": True})
            fake_herdr = mock.Mock()

            def ok_clone_fleet(_cfg: Any, **kw: Any) -> dict[str, Any]:
                fleet_calls.append(dict(kw))
                return {
                    "dry_run": bool(kw.get("dry_run")),
                    "local_only": False,
                    "include_local": bool(kw.get("include_local")),
                    "host": "bay-claw",
                    "role": "master",
                    "name": kw["name"],
                    "owner": kw["owner"],
                    "remote_url": kw.get("remote_url") or "",
                    "hosts": {
                        "worker-a": {"ok": True, "status": "cloned", "cloned": True, "already_present": False, "failed": 0},
                        "worker-b": {"ok": False, "status": "offline", "error": "timeout", "cloned": False, "already_present": False, "failed": 0},
                    },
                    "offline_machines": ["worker-b"],
                    "summary": {
                        "ok": True,
                        "hosts_total": 1,
                        "failed_hosts": 0,
                        "cloned": 1,
                        "already_present": 0,
                        "would_clone": 0,
                        "offline_machines": 1,
                    },
                }

            buf_ok = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(self.ctl_mod, "clone_fleet_repo", side_effect=ok_clone_fleet),
                contextlib.redirect_stdout(buf_ok),
            ):
                rc = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "auto-app",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--token-file",
                        str(token_file),
                        "--proactive-config",
                        str(proactive_cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf_ok.getvalue())
            self.assertTrue(payload["fleet_sync"]["enabled"])
            self.assertTrue(payload["fleet_sync"]["summary"]["ok"])
            self.assertEqual(payload["fleet_sync"]["offline_machines"], ["worker-b"])
            self.assertEqual(len(fleet_calls), 1)
            self.assertFalse(fleet_calls[0]["include_local"])
            self.assertIsNone(fleet_calls[0]["repo_dir"])
            self.assertEqual(payload["proactive_register"]["status"], "registered")
            self.assertEqual(
                json.loads(proactive_cfg_path.read_text(encoding="utf-8"))["allow_repos"],
                ["dotfiles", "auto-app"],
            )

            fleet_calls.clear()
            buf_opt_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(
                    self.ctl_mod,
                    "clone_fleet_repo",
                    side_effect=AssertionError("clone_fleet_repo must not run with --no-fleet-sync"),
                ),
                contextlib.redirect_stdout(buf_opt_out),
            ):
                rc_oo = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "opt-out-app",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--no-fleet-sync",
                        "--no-proactive-register",
                        "--proactive-config",
                        str(proactive_cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_oo, 0)
            p_oo = json.loads(buf_opt_out.getvalue())
            self.assertFalse(p_oo["fleet_sync"]["enabled"])
            self.assertEqual(p_oo["fleet_sync"]["reason"], "cli_no_fleet_sync")
            self.assertFalse(p_oo["proactive_register"]["enabled"])
            self.assertEqual(p_oo["proactive_register"]["reason"], "cli_no_proactive_register")
            self.assertEqual(
                json.loads(proactive_cfg_path.read_text(encoding="utf-8"))["allow_repos"],
                ["dotfiles", "auto-app"],
            )

            ri_cfg_off = tmp / "repo-init-off.json"
            ri_cfg_off.write_text(
                json.dumps({"auto_onboard": False, "auto_fleet_sync": False, "auto_register_proactive": False}),
                encoding="utf-8",
            )
            buf_cfg_off = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(
                    self.ctl_mod,
                    "clone_fleet_repo",
                    side_effect=AssertionError("clone_fleet_repo must not run when config disables it"),
                ),
                contextlib.redirect_stdout(buf_cfg_off),
            ):
                rc_co = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "cfg-off-app",
                        "--repo-dir",
                        str(repo_dir),
                        "--repo-init-config",
                        str(ri_cfg_off),
                        "--proactive-config",
                        str(proactive_cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_co, 0)
            p_co = json.loads(buf_cfg_off.getvalue())
            self.assertFalse(p_co["fleet_sync"]["enabled"])
            self.assertEqual(p_co["fleet_sync"]["reason"], "config_disabled")
            self.assertFalse(p_co["proactive_register"]["enabled"])
            self.assertEqual(p_co["proactive_register"]["reason"], "config_disabled")

            def fail_clone_fleet(_cfg: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "dry_run": False,
                    "local_only": False,
                    "include_local": False,
                    "host": "bay-claw",
                    "role": "master",
                    "name": kw["name"],
                    "owner": kw["owner"],
                    "hosts": {
                        "worker-a": {
                            "ok": False,
                            "status": "clone_failed",
                            "error": f"git clone failed with gitea_token={secret}",
                            "cloned": False,
                            "already_present": False,
                            "failed": 1,
                        }
                    },
                    "offline_machines": [],
                    "summary": {
                        "ok": False,
                        "hosts_total": 1,
                        "failed_hosts": 1,
                        "cloned": 0,
                        "already_present": 0,
                        "would_clone": 0,
                        "offline_machines": 0,
                    },
                }

            buf_fail = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(self.ctl_mod, "clone_fleet_repo", side_effect=fail_clone_fleet),
                contextlib.redirect_stdout(buf_fail),
            ):
                rc_fail = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "auto-app",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--token-file",
                        str(token_file),
                        "--proactive-config",
                        str(proactive_cfg_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc_fail, 1)
            raw_out = buf_fail.getvalue()
            self.assertNotIn(secret, raw_out)
            p_fail = json.loads(raw_out)
            self.assertEqual(p_fail["stage"], "fleet_sync")
            self.assertEqual(p_fail["alert"]["reason_code"], "fleet_sync_failed")
            ledger = FactoryLedger(db_path=db_path)
            alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(alerts), 1)
            self.assertNotIn(secret, alerts[0].body or "")
            self.assertIn("--no-fleet-sync", build_repo_init_blocked_alert(
                owner="nevalions",
                name="auto-app",
                reason_code="fleet_sync_failed",
                fleet_sync_enabled=False,
            )["retry_cmd"])

            bad_proactive = tmp / "bad-proactive.json"
            bad_proactive.write_text("{bad", encoding="utf-8")
            buf_pfail = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.ctl_mod.subprocess, "run", side_effect=ok_run),
                mock.patch.object(self.ctl_mod, "_load_honcho_mcp_module", return_value=ok_honcho),
                mock.patch.object(self.ctl_mod, "_make_herdr_client", return_value=fake_herdr),
                mock.patch.object(self.ctl_mod, "clone_fleet_repo", side_effect=ok_clone_fleet),
                contextlib.redirect_stdout(buf_pfail),
            ):
                rc_pfail = self.ctl_mod.main(
                    [
                        "--db",
                        str(db_path),
                        "repo-init",
                        "auto-app",
                        "--repo-dir",
                        str(repo_dir),
                        "--no-onboard",
                        "--proactive-config",
                        str(bad_proactive),
                        "--json",
                    ]
                )
            self.assertEqual(rc_pfail, 1)
            p_pfail = json.loads(buf_pfail.getvalue())
            self.assertEqual(p_pfail["stage"], "proactive_register")
            self.assertEqual(p_pfail["alert"]["reason_code"], "proactive_register_failed")


class TestRepoInitCheckAndSpawnGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ctl_mod = _load_factory_ctl_module()

    def test_repo_init_check_cli_ready_missing_error_and_zero_secret_echo(self) -> None:
        secret = "tok_cli_secret_value_12345"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "repo-init.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "ci_required_secrets": ["HARBOR_USERNAME", "HARBOR_PASSWORD"],
                        "ci_required_variables": ["HARBOR_JOB_IMAGE"],
                    }
                ),
                encoding="utf-8",
            )
            ready_payload = {
                "ok": True,
                "ready": True,
                "repo": "nevalions/demo",
                "owner": "nevalions",
                "name": "demo",
                "required_secrets": ["HARBOR_USERNAME", "HARBOR_PASSWORD"],
                "required_variables": ["HARBOR_JOB_IMAGE"],
                "present_secrets": ["HARBOR_USERNAME", "HARBOR_PASSWORD"],
                "missing_secrets": [],
                "present_variables": ["HARBOR_JOB_IMAGE"],
                "missing_variables": [],
                "missing": [],
                "reason": "ready",
                "error_code": "",
                "error": "",
            }
            buf_ok = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod, "check_ci_readiness", return_value=ready_payload) as m_chk,
                contextlib.redirect_stdout(buf_ok),
            ):
                rc_ok = self.ctl_mod.main(
                    ["repo-init-check", "nevalions/demo", "--repo-init-config", str(cfg_path), "--json"]
                )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf_ok.getvalue())["ready"])
            self.assertEqual(m_chk.call_args.kwargs["cfg"].ci_required_variables, ("HARBOR_JOB_IMAGE",))

            missing_payload = dict(
                ready_payload,
                ready=False,
                present_secrets=["HARBOR_USERNAME"],
                missing_secrets=["HARBOR_PASSWORD"],
                missing=["secret:HARBOR_PASSWORD"],
                reason="missing: secret:HARBOR_PASSWORD",
            )
            buf_miss = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod, "check_ci_readiness", return_value=missing_payload),
                contextlib.redirect_stdout(buf_miss),
            ):
                rc_miss = self.ctl_mod.main(["repo-init-check", "nevalions/demo", "--json"])
            self.assertEqual(rc_miss, 1)
            self.assertEqual(json.loads(buf_miss.getvalue())["missing_secrets"], ["HARBOR_PASSWORD"])

            err_payload = dict(
                ready_payload,
                ok=False,
                ready=False,
                present_secrets=[],
                missing_secrets=["HARBOR_USERNAME", "HARBOR_PASSWORD"],
                present_variables=[],
                missing_variables=["HARBOR_JOB_IMAGE"],
                missing=["secret:HARBOR_USERNAME", "secret:HARBOR_PASSWORD", "variable:HARBOR_JOB_IMAGE"],
                error_code="http_403",
                error="Forgejo API HTTP 403",
                reason="http_403: Forgejo API HTTP 403",
            )
            buf_err = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod, "check_ci_readiness", return_value=err_payload),
                contextlib.redirect_stdout(buf_err),
            ):
                rc_err = self.ctl_mod.main(["repo-init-check", "nevalions/demo", "--json"])
            self.assertEqual(rc_err, 1)
            self.assertNotIn(secret, buf_err.getvalue())

            bad_cfg = Path(td) / "bad.json"
            bad_cfg.write_text("{broken", encoding="utf-8")
            buf_bad = io.StringIO()
            with contextlib.redirect_stdout(buf_bad):
                rc_bad = self.ctl_mod.main(
                    ["repo-init-check", "nevalions/demo", "--repo-init-config", str(bad_cfg), "--json"]
                )
            self.assertEqual(rc_bad, 1)
            self.assertEqual(json.loads(buf_bad.getvalue())["error_code"], "invalid_config")

    def test_permissions_and_docs_include_repo_init_check_and_gate_rules(self) -> None:
        perms = json.loads(PERMISSIONS_PATH.read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl repo-init-check)", ceo_allow)
        regex_rules = [r[len("command(regex:") : -1] for r in ceo_allow if r.startswith("command(regex:^factory-ctl")]
        self.assertTrue(
            any(re.match(pat, "factory-ctl --on archlinux repo-init-check nevalions/demo --json") for pat in regex_rules)
        )

        skill_text = (ROOT / "codex-skills/.agents/skills/repo-init/SKILL.md").read_text(encoding="utf-8")
        proactive_text = PROACTIVE_PROMPT_PATH.read_text(encoding="utf-8")
        ceo_text = CEO_PROMPT_PATH.read_text(encoding="utf-8")
        for doc_name, doc_text in (("SKILL.md", skill_text), ("proactive.md", proactive_text), ("ceo.md", ceo_text)):
            with self.subTest(doc=doc_name):
                self.assertIn("repo-init-check", doc_text)
                self.assertIn(".forgejo/workflows/ci.yml", doc_text)

    def test_cmd_spawn_gates_new_repo_ci_bead_and_supports_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_root = Path(td) / "wine-quota"
            repo_root.mkdir()
            policy = types.SimpleNamespace(repo_root=str(repo_root), repo_name="wine-quota", delivery_style="pr_ci")
            fake_ctl = mock.Mock()
            fake_ctl.find_lane.return_value = None
            fake_ctl.fleet_config.is_master.return_value = False
            fake_ctl.check_honcho_readiness.return_value = {"ok": True}
            fake_ctl.spawn.return_value.to_dict.return_value = {"lane_id": "wine-quota-1"}
            gated_meta = {
                "id": "wq-1",
                "title": "Onboard wine-quota: add Forgejo CI workflow and Wolfi Dockerfile",
                "description": (
                    "Marker: repo-onboard:nevalions/wine-quota:new-repo\n"
                    "Blocked-By-Repos: ci-images:ci-1\n"
                    "Requires-CI-Readiness: nevalions/wine-quota\n"
                ),
                "labels": ["auto-factory", "ci-gated"],
                "status": "open",
                "priority": 2,
            }

            clean_env = {"HOME": td, "XDG_CONFIG_HOME": td}
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(self.ctl_mod, "_make_controller", return_value=fake_ctl),
                mock.patch.object(self.ctl_mod, "resolve_repo_policy", return_value=policy),
                mock.patch.object(self.ctl_mod, "_read_beads_issue", return_value=gated_meta),
                mock.patch("lib.beads.get_fresh_bead_snapshot", return_value=({"status": "open"}, None)),
                contextlib.redirect_stderr(err_buf),
            ):
                rc_blocked = self.ctl_mod.main(["spawn", "--repo", str(repo_root), "wq-1"])
            self.assertEqual(rc_blocked, 2)
            self.assertIn("ci_prerequisites_missing", err_buf.getvalue())
            self.assertIn("repo-init-check nevalions/wine-quota --json", err_buf.getvalue())
            fake_ctl.spawn.assert_not_called()

            out_ready = io.StringIO()
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(self.ctl_mod, "_make_controller", return_value=fake_ctl),
                mock.patch.object(self.ctl_mod, "resolve_repo_policy", return_value=policy),
                mock.patch.object(self.ctl_mod, "_read_beads_issue", return_value=gated_meta),
                mock.patch("lib.beads.get_fresh_bead_snapshot", return_value=({"status": "closed"}, None)),
                mock.patch.object(self.ctl_mod, "check_ci_readiness", return_value={"ok": True, "ready": True}),
                contextlib.redirect_stdout(out_ready),
            ):
                rc_ready = self.ctl_mod.main(["spawn", "--repo", str(repo_root), "wq-1"])
            self.assertEqual(rc_ready, 0)
            fake_ctl.spawn.assert_called_once()

            fake_ctl.spawn.reset_mock()
            bad_cfg = Path(td) / "bad-repo-init.json"
            bad_cfg.write_text("{broken", encoding="utf-8")
            err_bad_cfg = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FACTORY_REPO_INIT_CONFIG": str(bad_cfg)}),
                mock.patch.object(self.ctl_mod, "_make_controller", return_value=fake_ctl),
                mock.patch.object(self.ctl_mod, "resolve_repo_policy", return_value=policy),
                mock.patch.object(self.ctl_mod, "_read_beads_issue", return_value=gated_meta),
                contextlib.redirect_stderr(err_bad_cfg),
            ):
                rc_bad_cfg = self.ctl_mod.main(["spawn", "--repo", str(repo_root), "wq-1"])
            self.assertEqual(rc_bad_cfg, 2)
            self.assertIn("ci_prerequisites_missing", err_bad_cfg.getvalue())
            self.assertIn("ci_readiness_check_failed:invalid_config", err_bad_cfg.getvalue())
            fake_ctl.spawn.assert_not_called()

            fake_ctl.spawn.reset_mock()
            out_skip = io.StringIO()
            with (
                mock.patch.object(self.ctl_mod, "_make_controller", return_value=fake_ctl),
                mock.patch.object(self.ctl_mod, "resolve_repo_policy", return_value=policy),
                mock.patch.object(self.ctl_mod, "_read_beads_issue", return_value=gated_meta),
                contextlib.redirect_stdout(out_skip),
            ):
                rc_skip = self.ctl_mod.main(["spawn", "--repo", str(repo_root), "wq-1", "--skip-ci-readiness"])
            self.assertEqual(rc_skip, 0)
            fake_ctl.spawn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
