#!/usr/bin/env python3
"""Offline unit tests for `factory-ctl fleet clone-repo` and `lib/fleet.py` clone helpers."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FACTORY_DIR = ROOT / "factory/.config/factory"
FACTORY_CTL_PATH = ROOT / "factory/.local/bin/factory-ctl"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.fleet import (  # noqa: E402
    FleetConfig,
    FleetMachine,
    _validate_clone_remote_url,
    _validate_clone_slug,
    clone_fleet_repo,
    clone_local_repo,
    format_fleet_clone_repo_text,
)


def _load_factory_ctl():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_clone_mod", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_bare_repo_with_beads(tmp: Path, name: str = "demo-app") -> Path:
    seed = tmp / f"seed-{name}"
    bare = tmp / f"{name}.git"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=seed, check=True, capture_output=True)
    (seed / "README.md").write_text("# demo\n", encoding="utf-8")
    beads = seed / ".beads"
    beads.mkdir()
    (beads / "config.yaml").write_text("export:\n  auto: false\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "clone", "--bare", str(seed), str(bare)], check=True, capture_output=True)
    return bare


class TestFleetCloneValidation(unittest.TestCase):
    def test_slug_validation(self) -> None:
        self.assertEqual(_validate_clone_slug("wine-quota", "repo"), "wine-quota")
        self.assertEqual(_validate_clone_slug("repo.v2_test", "repo"), "repo.v2_test")
        for bad in ("", ".", "..", "-flag", "a/b", "a\\b", "bad name", "bad\nname"):
            with self.subTest(slug=bad):
                with self.assertRaises(ValueError):
                    _validate_clone_slug(bad, "repo")

    def test_remote_url_validation_blocks_embedded_credentials(self) -> None:
        for good in (
            "ssh://git@git.butakov.su:2222/nevalions/demo.git",
            "git@git.butakov.su:nevalions/demo.git",
            "https://git.butakov.su/nevalions/demo.git",
            "/tmp/repos/demo.git",
        ):
            with self.subTest(url=good):
                self.assertEqual(_validate_clone_remote_url(good), good)
        for bad in (
            "",
            "-oProxyCommand=id",
            "https://user:secret@git.butakov.su/nevalions/demo.git",
            "https://tok123@git.butakov.su/nevalions/demo.git",
            "http://token:pass@git.butakov.su/nevalions/demo.git",
            "ssh://git:secret@git.butakov.su:2222/nevalions/demo.git",
            "git:secret@git.butakov.su:nevalions/demo.git",
            "https://git.butakov.su/nevalions/demo.git?access_token=abc",
            "https://git.butakov.su/nevalions/demo.git?token=abc",
            "https://git.butakov.su/nevalions/demo.git?private_token=abc",
            "https://git.butakov.su/nevalions/demo.git?password=abc",
            "ssh://git@git.butakov.su:2222/nevalions/demo.git?token=abc",
            "https://git.butakov.su/nevalions/demo.git trailing",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    _validate_clone_remote_url(bad)


class TestCloneLocalRepo(unittest.TestCase):
    def test_fresh_clone_runs_dolt_bootstrap_and_strips_secret_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bare = _make_bare_repo_with_beads(tmp, "wine-quota")
            dest = tmp / "work" / "wine-quota"
            calls: list[tuple[list[str], dict[str, str]]] = []
            real_run = subprocess.run

            def spy_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = dict(kwargs.get("env") or {})
                calls.append((list(cmd), env))
                if cmd[0] == "bd" and cmd[1:3] == ["bootstrap", "--yes"]:
                    cwd = Path(str(kwargs["cwd"]))
                    os.chmod(cwd / ".beads", 0o755)
                    return subprocess.CompletedProcess(cmd, 0, stdout="bootstrapped\n", stderr="")
                return real_run(cmd, **kwargs)

            with mock.patch.dict(
                os.environ,
                {
                    "FORGEJO_TOKEN": "SUPER_FORGEJO_SECRET",
                    "GITEA_TOKEN": "SUPER_GITEA_SECRET",
                    "HONCHO_API_KEY": "SUPER_HONCHO_SECRET",
                },
                clear=False,
            ):
                res = clone_local_repo(
                    "wine-quota",
                    owner="nevalions",
                    repo_dir=dest,
                    remote_url=str(bare),
                    run_fn=spy_run,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "cloned")
            self.assertTrue(res["cloned"])
            self.assertFalse(res["already_present"])
            self.assertFalse(res["dirty"])
            self.assertTrue(res["bootstrapped"])
            self.assertEqual(res["failed"], 0)
            self.assertTrue((dest / ".git").exists())
            self.assertEqual(stat.S_IMODE((dest / ".beads").lstat().st_mode), 0o700)

            role = real_run(
                ["git", "config", "--local", "--get", "beads.role"],
                cwd=dest,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            hooks = real_run(
                ["git", "config", "--local", "--get", "core.hooksPath"],
                cwd=dest,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(role, "maintainer")
            self.assertEqual(hooks, ".githooks")

            self.assertTrue(any(c[0][:3] == ["git", "clone", "--"] for c in calls))
            self.assertTrue(any(c[0] == ["bd", "bootstrap", "--yes"] for c in calls))
            for _cmd, env in calls:
                self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
                self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")
                self.assertNotIn("FORGEJO_TOKEN", env)
                self.assertNotIn("GITEA_TOKEN", env)
                self.assertNotIn("HONCHO_API_KEY", env)

    def test_already_present_dirty_clone_preserved_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bare = _make_bare_repo_with_beads(tmp, "demo-dirty")
            dest = tmp / "demo-dirty"
            subprocess.run(["git", "clone", str(bare), str(dest)], check=True, capture_output=True)
            dirty_file = dest / "README.md"
            dirty_file.write_text("# local unsaved edit\n", encoding="utf-8")
            untracked = dest / "notes.tmp"
            untracked.write_text("keep me\n", encoding="utf-8")

            embedded = dest / ".beads" / "embeddeddolt" / "demo" / ".dolt" / "noms"
            embedded.mkdir(parents=True)
            (dest / ".beads" / "metadata.json").write_text(
                json.dumps({"dolt_mode": "embedded", "dolt_database": "demo"}),
                encoding="utf-8",
            )
            (dest / ".beads" / "embeddeddolt" / "demo" / ".dolt" / "repo_state.json").write_text("{}", encoding="utf-8")
            (embedded / "manifest").write_text("ok", encoding="utf-8")
            os.chmod(dest / ".beads", 0o755)

            commands_seen: list[list[str]] = []
            real_run = subprocess.run

            def spy_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                commands_seen.append(list(cmd))
                if cmd[0] == "bd":
                    raise AssertionError("bd bootstrap must be skipped when embedded Dolt DB is healthy")
                return real_run(cmd, **kwargs)

            res1 = clone_local_repo(
                "demo-dirty",
                repo_dir=dest,
                remote_url=str(bare),
                run_fn=spy_run,
            )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["status"], "already_present")
            self.assertFalse(res1["cloned"])
            self.assertTrue(res1["already_present"])
            self.assertTrue(res1["dirty"])
            self.assertFalse(res1["bootstrapped"])
            self.assertEqual(dirty_file.read_text(encoding="utf-8"), "# local unsaved edit\n")
            self.assertEqual(untracked.read_text(encoding="utf-8"), "keep me\n")
            self.assertEqual(stat.S_IMODE((dest / ".beads").lstat().st_mode), 0o700)
            self.assertIn("chmod 700 .beads", res1["actions"])
            self.assertIn("git config --local beads.role maintainer", res1["actions"])
            self.assertIn("git config --local core.hooksPath .githooks", res1["actions"])
            self.assertFalse(any(c[:2] == ["git", "clone"] for c in commands_seen))

            res2 = clone_local_repo(
                "demo-dirty",
                repo_dir=dest,
                remote_url=str(bare),
                run_fn=spy_run,
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["status"], "already_present")
            self.assertTrue(res2["dirty"])
            self.assertEqual(res2["actions"], [])

    def test_conflict_non_git_fails_closed_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            non_git = tmp / "existing-dir"
            non_git.mkdir()
            sentinel = non_git / "important.txt"
            sentinel.write_text("do not delete\n", encoding="utf-8")

            res = clone_local_repo("existing-dir", repo_dir=non_git, remote_url="ssh://git@example.com/o/r.git")
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "conflict_non_git")
            self.assertEqual(res["failed"], 1)
            self.assertTrue(sentinel.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not delete\n")

    def test_dry_run_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "nested" / "new-repo"
            res = clone_local_repo(
                "new-repo",
                repo_dir=dest,
                dry_run=True,
                run_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no subprocess in dry-run")),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "would_clone")
            self.assertFalse(dest.exists())
            self.assertFalse(dest.parent.exists())
            self.assertTrue(any("git clone --" in a for a in res["actions"]))

    def test_clone_and_bootstrap_errors_scrub_secrets(self) -> None:
        secret = "tok_ultra_secret_9988"

        def fail_clone(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd,
                128,
                stdout="",
                stderr=f"fatal: access_token={secret} forgejo_token: {secret} {secret}",
            )

        with tempfile.TemporaryDirectory() as td:
            res = clone_local_repo(
                "sec-repo",
                repo_dir=Path(td) / "sec-repo",
                secrets=(secret,),
                run_fn=fail_clone,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "clone_failed")
            self.assertNotIn(secret, res["error"])
            self.assertIn("[REDACTED]", res["error"])


class TestCloneFleetRepoAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.ctl_mod = _load_factory_ctl()

    def test_online_worker_cloned_offline_skipped_without_failing_localhost(self) -> None:
        cfg = FleetConfig(role="master", host_name="bay-claw")
        machines = [
            FleetMachine(name="worker-online", state="connected"),
            FleetMachine(name="worker-offline", state="disconnected", why="timeout"),
        ]
        remote_calls: list[tuple[str, dict[str, object]]] = []

        def fake_remote(machine: str, **kwargs: object) -> dict[str, object]:
            remote_calls.append((machine, dict(kwargs)))
            return {
                "ok": True,
                "status": "cloned",
                "cloned": True,
                "already_present": False,
                "dirty": False,
                "bootstrapped": True,
                "actions": ["git clone", "bd bootstrap --yes"],
                "failed": 0,
            }

        report = clone_fleet_repo(
            cfg,
            name="wine-quota",
            owner="nevalions",
            include_local=False,
            machines_override=machines,
            remote_clone_fn=fake_remote,
        )
        self.assertTrue(report["summary"]["ok"])
        self.assertEqual(report["summary"]["cloned"], 1)
        self.assertEqual(report["summary"]["failed_hosts"], 0)
        self.assertEqual(report["summary"]["offline_machines"], 1)
        self.assertEqual(report["offline_machines"], ["worker-offline"])
        self.assertEqual(report["hosts"]["worker-offline"]["status"], "offline")
        self.assertEqual([c[0] for c in remote_calls], ["worker-online"])
        self.assertIsNone(remote_calls[0][1]["repo_dir"])
        self.assertIsNone(remote_calls[0][1]["remote_url"])
        rendered = format_fleet_clone_repo_text(report)
        self.assertIn("worker-offline: offline", rendered)
        self.assertIn("worker-online: ok=True status=cloned", rendered)

    def test_online_worker_failure_marks_summary_failed_and_scrubs_token(self) -> None:
        secret = "tok_remote_fail_7766"
        cfg = FleetConfig(role="master", host_name="bay-claw")
        machines = [FleetMachine(name="archlinux", state="connected")]

        def fake_remote_run(machine: str, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            self.assertNotIn(secret, " ".join(argv))
            self.assertNotIn("--token-file", argv)
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr=f"Authorization: token {secret} gitea_token={secret} private_token: {secret}",
            )

        with mock.patch("lib.fleet.run_remote_factory_ctl", side_effect=fake_remote_run):
            report = clone_fleet_repo(
                cfg,
                name="wine-quota",
                include_local=False,
                machines_override=machines,
                secrets=(secret,),
            )

        self.assertFalse(report["summary"]["ok"])
        self.assertEqual(report["summary"]["failed_hosts"], 1)
        err = report["hosts"]["archlinux"]["error"]
        self.assertNotIn(secret, err)
        self.assertIn("[REDACTED]", err)
        rendered = format_fleet_clone_repo_text(report)
        self.assertNotIn(secret, rendered)

    def test_cli_clone_repo_local_remote_only_and_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path = tmp / "fleet.json"
            cfg_path.write_text(json.dumps({"role": "standalone", "host_name": "local-box"}), encoding="utf-8")
            dest = tmp / "cli-demo"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = self.ctl_mod.main(
                    [
                        "fleet",
                        "clone-repo",
                        "cli-demo",
                        "--repo-dir",
                        str(dest),
                        "--local",
                        "--dry-run",
                        "--json",
                        "--config",
                        str(cfg_path),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["summary"]["ok"])
            self.assertEqual(payload["hosts"]["local-box"]["status"], "would_clone")

            with contextlib.redirect_stderr(io.StringIO()):
                rc_bad = self.ctl_mod.main(
                    [
                        "fleet",
                        "clone-repo",
                        "cli-demo",
                        "--local",
                        "--remote-only",
                        "--config",
                        str(cfg_path),
                    ]
                )
            self.assertEqual(rc_bad, 1)

        captured: dict[str, object] = {}

        def fake_remote(machine: str, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["machine"] = machine
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch.object(self.ctl_mod, "run_remote_factory_ctl", side_effect=fake_remote):
            rc_on = self.ctl_mod.main(
                ["--on", "archlinux", "fleet", "clone-repo", "wine-quota", "--local", "--json"]
            )
        self.assertEqual(rc_on, 0)
        self.assertEqual(captured["machine"], "archlinux")
        self.assertEqual(captured["kwargs"]["timeout_s"], 150.0)


if __name__ == "__main__":
    unittest.main()
