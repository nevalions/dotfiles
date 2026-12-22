"""Unit tests for Factory spawn user notes, CLI flags, prompts, and HQ TUI spawn hook."""

from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL_PATH = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
PROMPTS_DIR = FACTORY_CFG / "prompts"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

import lib.controller as controller_mod  # noqa: E402
from lib.beads import BeadIssue  # noqa: E402
from lib.controller import FactoryController, merge_body_with_user_note  # noqa: E402
from lib.fleet import FleetConfig  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-spawn-note-env-")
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
    for key in (
        "FACTORY_FLEET_ROLE",
        "FACTORY_MASTER",
        "FACTORY_PROACTIVE_ENABLED",
        "FACTORY_KUBE_WATCH_ENABLED",
    ):
        os.environ.pop(key, None)


def tearDownModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    if _TEST_ENV_PATCH is not None:
        _TEST_ENV_PATCH.stop()
        _TEST_ENV_PATCH = None
    if _TEST_ENV_TMPDIR is not None:
        _TEST_ENV_TMPDIR.cleanup()
        _TEST_ENV_TMPDIR = None


def _load_factory_ctl_module() -> Any:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_spawn_note_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_git_repo(parent: Path, name: str = "demo-repo") -> Path:
    repo = (parent / name).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return repo


class TestMergeBodyWithUserNote(unittest.TestCase):
    def test_empty_or_whitespace_note_returns_body(self) -> None:
        self.assertEqual(merge_body_with_user_note("Original body", ""), "Original body")
        self.assertEqual(merge_body_with_user_note("Original body", "   \n\t "), "Original body")
        self.assertEqual(merge_body_with_user_note("", ""), "")

    def test_empty_or_whitespace_body_returns_trimmed_note(self) -> None:
        self.assertEqual(merge_body_with_user_note("", "  Focus on tests  "), "Focus on tests")
        self.assertEqual(merge_body_with_user_note("  \n ", "Focus on tests"), "Focus on tests")

    def test_merges_body_and_note_with_operator_heading(self) -> None:
        merged = merge_body_with_user_note("Original spec\n\n", "  Preserve API compatibility  ")
        self.assertEqual(merged, "Original spec\n\n## Operator Instructions\nPreserve API compatibility")

    def test_idempotent_when_identical_or_already_merged(self) -> None:
        self.assertEqual(merge_body_with_user_note("Check edge cases", "Check edge cases"), "Check edge cases")
        once = merge_body_with_user_note("Original spec", "Use strict mode")
        twice = merge_body_with_user_note(once, "Use strict mode")
        self.assertEqual(twice, once)
        self.assertEqual(twice.count("## Operator Instructions"), 1)


class TestControllerSpawnUserNote(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-spawn-ctrl-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.repo = _init_git_repo(self.tmp_path)
        self.wt_base = self.tmp_path / "worktrees"
        self.ledger = FactoryLedger(db_path=self.tmp_path / "factory.db")
        self.jev = FactoryJevRouter()
        self.ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            jev=self.jev,
            dry_run=True,
            prompts_dir=PROMPTS_DIR,
        )

    def test_spawn_existing_bead_merges_user_note_and_passes_to_gate1(self) -> None:
        captured_gate1: dict[str, Any] = {}
        orig_gate1 = self.jev.gate1_intake

        def _spy_gate1(**kwargs: Any) -> Any:
            captured_gate1.update(kwargs)
            return orig_gate1(**kwargs)

        bead_data = {
            "id": "demo-101",
            "title": "Fix caching behavior",
            "description": "Cache entries expire prematurely under load.",
        }
        with (
            mock.patch.object(controller_mod, "_read_beads_issue", return_value=bead_data),
            mock.patch.object(self.jev, "gate1_intake", side_effect=_spy_gate1),
        ):
            lane = self.ctl.spawn(
                self.repo,
                "demo-101",
                user_note="  Verify in cache.py with unit tests  ",
                worktree_base_dir=self.wt_base,
                use_herdr_worktree=False,
                focus=False,
            )

        task_json = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
        expected_body = (
            "Cache entries expire prematurely under load.\n\n"
            "## Operator Instructions\n"
            "Verify in cache.py with unit tests"
        )
        self.assertEqual(task_json["body"], expected_body)
        self.assertEqual(task_json["user_note"], "Verify in cache.py with unit tests")
        self.assertEqual(captured_gate1["body"], expected_body)
        self.assertTrue(captured_gate1["computed"]["brief_quality"])

    def test_spawn_without_user_note_omits_user_note_key(self) -> None:
        bead_data = {
            "id": "demo-102",
            "title": "Update parser.py validation",
            "description": "Reject malformed timestamps in parser.py.",
        }
        with mock.patch.object(controller_mod, "_read_beads_issue", return_value=bead_data):
            lane = self.ctl.spawn(
                self.repo,
                "demo-102",
                user_note="   ",
                worktree_base_dir=self.wt_base,
                use_herdr_worktree=False,
                focus=False,
            )

        task_json = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_json["body"], "Reject malformed timestamps in parser.py.")
        self.assertNotIn("user_note", task_json)


class TestFactoryCtlSpawnNoteAndHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-ctl-spawn-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.repo = _init_git_repo(self.tmp_path)
        self.wt_base = self.tmp_path / "worktrees"
        self.db_path = self.tmp_path / "factory.db"
        self.cli = _load_factory_ctl_module()

    def test_spawn_parser_accepts_note_and_annotation_aliases(self) -> None:
        parser = self.cli.build_parser()
        default_args = parser.parse_args(["spawn", "demo-1"])
        self.assertEqual(default_args.note, "")

        note_args = parser.parse_args(["spawn", "demo-1", "--note", "Keep diff minimal"])
        self.assertEqual(note_args.note, "Keep diff minimal")

        ann_args = parser.parse_args(["spawn", "demo-1", "--annotation", "Check retries"])
        self.assertEqual(ann_args.note, "Check retries")

    def test_cmd_spawn_existing_bead_passes_note_to_controller(self) -> None:
        parser = self.cli.build_parser()
        args = parser.parse_args(
            [
                "--db",
                str(self.db_path),
                "--dry-run",
                "spawn",
                "demo-201",
                "--repo",
                str(self.repo),
                "--note",
                "Add regression test",
                "--worktree-dir",
                str(self.wt_base),
                "--git-worktree-only",
                "--no-focus",
            ]
        )
        bead_data = {
            "id": "demo-201",
            "title": "Fix timeout in worker.py",
            "description": "Worker stalls when upstream closes socket.",
        }
        out = io.StringIO()
        with (
            mock.patch.object(controller_mod, "_read_beads_issue", return_value=bead_data),
            mock.patch.object(FactoryController, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
            contextlib.redirect_stdout(out),
        ):
            rc = self.cli.cmd_spawn(args)

        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["issue_id"], "demo-201")
        ledger = FactoryLedger(db_path=self.db_path)
        lane = ledger.list_lanes(active_only=False)[0]
        task_json = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_json["user_note"], "Add regression test")
        self.assertEqual(
            task_json["body"],
            "Worker stalls when upstream closes socket.\n\n## Operator Instructions\nAdd regression test",
        )

    def test_cmd_spawn_new_with_body_and_note_merges_without_duplication(self) -> None:
        parser = self.cli.build_parser()
        args = parser.parse_args(
            [
                "--db",
                str(self.db_path),
                "--dry-run",
                "spawn",
                "--repo",
                str(self.repo),
                "--new",
                "Add health endpoint",
                "--body",
                "Expose /healthz returning 200 OK.",
                "--annotation",
                "Include unit tests in tests/test_health.py",
                "--worktree-dir",
                str(self.wt_base),
                "--git-worktree-only",
                "--no-focus",
            ]
        )
        created_calls: list[dict[str, Any]] = []

        def _fake_create_bead(repo_root: Path, title: str, *, description: str = "", priority: int = 2, labels: Any = ()) -> BeadIssue:
            created_calls.append(
                {
                    "repo_root": repo_root,
                    "title": title,
                    "description": description,
                    "priority": priority,
                    "labels": list(labels),
                }
            )
            return BeadIssue(
                id="demo-301",
                title=title,
                status="open",
                priority=priority,
                repo="demo-repo",
                repo_path=str(repo_root),
                description=description,
            )

        out = io.StringIO()
        with (
            mock.patch.object(self.cli, "create_bead", side_effect=_fake_create_bead),
            mock.patch.object(FactoryController, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
            contextlib.redirect_stdout(out),
        ):
            rc = self.cli.cmd_spawn(args)

        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["issue_id"], "demo-301")
        self.assertEqual(len(created_calls), 1)
        expected_desc = (
            "Expose /healthz returning 200 OK.\n\n"
            "## Operator Instructions\n"
            "Include unit tests in tests/test_health.py"
        )
        self.assertEqual(created_calls[0]["description"], expected_desc)

        ledger = FactoryLedger(db_path=self.db_path)
        lane = ledger.list_lanes(active_only=False)[0]
        task_json = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_json["body"], expected_desc)
        self.assertEqual(task_json["body"].count("## Operator Instructions"), 1)
        self.assertEqual(task_json["user_note"], "Include unit tests in tests/test_health.py")

    def test_sync_local_after_remote_spawn_new_does_not_crash(self) -> None:
        with mock.patch.object(self.cli, "FactoryLedger") as mock_ledger:
            self.cli._sync_local_after_remote_bead_action(
                ["spawn", "--repo", "/remote/nonexistent/repo", "--new", "Remote task", "--note", "Run checks"],
                stdout='{"lane_id": "repo-1", "issue_id": "repo-1"}',
            )
        mock_ledger.assert_not_called()

    def test_hq_tui_hooks_spawn_action_local_and_remote(self) -> None:
        parser = self.cli.build_parser()
        tui_args = parser.parse_args(["stats", "--watch"])
        with mock.patch.object(self.cli, "load_fleet_config", return_value=FleetConfig(role="master", host_name="bay-claw")):
            hooks = self.cli._make_hq_tui_hooks(tui_args)

        spawn_fn = hooks.get("spawn_action_fn")
        self.assertTrue(callable(spawn_fn))

        seen_parsed: list[argparse.Namespace] = []

        def _fake_cmd_spawn(parsed: argparse.Namespace) -> int:
            seen_parsed.append(parsed)
            print(json.dumps({"lane_id": "demo-repo-demo-9", "issue_id": "demo-9"}))
            return 0

        orig_build_parser = self.cli.build_parser

        def _patched_parser() -> argparse.ArgumentParser:
            p = orig_build_parser()
            for action in p._actions:
                if isinstance(action, argparse._SubParsersAction):
                    action.choices["spawn"].set_defaults(func=_fake_cmd_spawn)
            return p

        with mock.patch.object(self.cli, "build_parser", side_effect=_patched_parser):
            local_msg = spawn_fn("", ["demo-9", "--repo", str(self.repo), "--note", "Use fast path"])

        self.assertEqual(local_msg, "Spawned demo-repo-demo-9")
        self.assertEqual(len(seen_parsed), 1)
        self.assertEqual(seen_parsed[0].first, "demo-9")
        self.assertEqual(seen_parsed[0].note, "Use fast path")

        with mock.patch.object(
            self.cli,
            "run_remote_factory_json",
            return_value={"lane_id": "demo-repo-demo-10", "issue_id": "demo-10"},
        ) as mock_remote:
            remote_msg = spawn_fn("archlinux", ["--repo", "/home/linroot/code/demo", "--new", "Remote item", "--note", "Check CI"])

        self.assertEqual(remote_msg, "[archlinux] spawned demo-repo-demo-10")
        mock_remote.assert_called_once_with(
            "archlinux",
            ["spawn", "--repo", "/home/linroot/code/demo", "--new", "Remote item", "--note", "Check CI"],
            timeout_s=150.0,
        )

    def test_cmd_spawn_existing_lane_forwards_note_and_no_focus(self) -> None:
        parser = self.cli.build_parser()
        args = parser.parse_args(
            [
                "--db",
                str(self.db_path),
                "--dry-run",
                "spawn",
                "--repo",
                str(self.repo),
                "demo-401",
                "--note=-leading dash note",
                "--worktree-dir",
                str(self.wt_base),
                "--git-worktree-only",
                "--no-focus",
            ]
        )
        bead_data = {
            "id": "demo-401",
            "title": "Existing lane bead",
            "description": "Original description",
        }
        with (
            mock.patch.object(controller_mod, "_read_beads_issue", return_value=bead_data),
            mock.patch.object(FactoryController, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.cli.cmd_spawn(args)

        args_resume = parser.parse_args(
            [
                "--db",
                str(self.db_path),
                "--dry-run",
                "spawn",
                "--repo",
                str(self.repo),
                "demo-401",
                "--note=Follow-up unblock hint",
                "--worktree-dir",
                str(self.wt_base),
                "--git-worktree-only",
                "--no-focus",
            ]
        )
        out = io.StringIO()
        with (
            mock.patch.object(FactoryController, "resume", autospec=True, side_effect=FactoryController.resume) as resume_spy,
            contextlib.redirect_stdout(out),
        ):
            rc = self.cli.cmd_spawn(args_resume)

        self.assertEqual(rc, 0)
        self.assertEqual(resume_spy.call_count, 1)
        self.assertFalse(resume_spy.call_args.kwargs["focus"])
        self.assertEqual(resume_spy.call_args.kwargs["user_note"], "Follow-up unblock hint")
        resumed_payload = json.loads(out.getvalue())
        self.assertEqual(resumed_payload["action"], "resumed_lane")
        lane = FactoryLedger(db_path=self.db_path).list_lanes(active_only=False)[0]
        task_json = json.loads((Path(lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_json["user_note"], "Follow-up unblock hint")
        self.assertIn("Follow-up unblock hint", task_json["body"])

    def test_hq_tui_spawn_action_forwards_global_flags_and_wraps_system_exit(self) -> None:
        parser = self.cli.build_parser()
        tui_args = parser.parse_args(["--db", str(self.db_path), "--dry-run", "--max-lanes", "3", "stats", "--watch"])
        with mock.patch.object(self.cli, "load_fleet_config", return_value=FleetConfig(role="master", host_name="bay-claw")):
            hooks = self.cli._make_hq_tui_hooks(tui_args)
        spawn_fn = hooks["spawn_action_fn"]

        seen_parsed: list[argparse.Namespace] = []

        def _fake_cmd_spawn(parsed: argparse.Namespace) -> int:
            seen_parsed.append(parsed)
            print(json.dumps({"action": "resumed_lane", "lane": {"lane_id": "demo-repo-demo-9", "issue_id": "demo-9"}}))
            return 0

        orig_build_parser = self.cli.build_parser

        def _patched_parser() -> argparse.ArgumentParser:
            p = orig_build_parser()
            for action in p._actions:
                if isinstance(action, argparse._SubParsersAction):
                    action.choices["spawn"].set_defaults(func=_fake_cmd_spawn)
            return p

        with mock.patch.object(self.cli, "build_parser", side_effect=_patched_parser):
            msg = spawn_fn("", ["--repo", str(self.repo), "demo-9", "--note=-dash note"])
        self.assertEqual(msg, "Spawned demo-repo-demo-9")
        self.assertEqual(seen_parsed[0].db, str(self.db_path))
        self.assertTrue(seen_parsed[0].dry_run)
        self.assertEqual(seen_parsed[0].max_lanes, 3)
        self.assertEqual(seen_parsed[0].note, "-dash note")

        with self.assertRaises(RuntimeError):
            spawn_fn("", ["--unknown-flag-xyz"])


class TestRolePromptsMentionUserNote(unittest.TestCase):
    def test_prompts_honor_user_note_within_line_cap(self) -> None:
        for name in ("orchestrator.md", "brain.md", "builder.md"):
            text = (PROMPTS_DIR / name).read_text(encoding="utf-8")
            self.assertIn("user_note", text, f"{name} should reference user_note")
            self.assertLess(len(text.splitlines()), 80, f"{name} exceeds 80-line cap")


if __name__ == "__main__":
    unittest.main()
