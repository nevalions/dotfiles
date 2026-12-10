"""Regression tests for the Factory KPI wave-1 artifact gate fixes (A1-A6).

A1: freeze_candidate must not report ``all_passed=True`` for an empty checks list.
    It must also record an explicit ``checks_missing`` boolean in checks.json.
A2: preflight_candidate must require at least one check and all checks passing
    before ``ready_for_review`` is true, and must surface ``checks_count == 0``
    explicitly (via ``checks_missing``) in preflight.json.
A3: candidate submission is gated on checks being present and passing; a
    missing/failing checks set emits ``stage_transition reason=checks_rejected``,
    keeps the lane in ``implement`` and nudges the builder with ``fix_checks``
    without incrementing ``repair_rounds``.
A4: a FIX verdict with no keyed ``[KEY-*]`` findings writes
    ``.factory/review.format_error.json`` and re-nudges the brain without
    incrementing rounds; only after the retry budget is exhausted does it fall
    back to ``KEY-GENERIC`` (which is excluded from the per-finding cap).
A5/A6: review and repair nudges reference ``plan.md``, ``checks.json`` and
    ``adversarial.md`` (when present) in addition to the prior files.
"""

from __future__ import annotations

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
PROMPTS_DIR = FACTORY_CFG / "prompts"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import (  # noqa: E402
    factory_dir,
    freeze_candidate,
    preflight_candidate,
    read_json,
    write_json,
)
from lib.controller import (  # noqa: E402
    FactoryController,
    _agent_name,
    _repair_nudge_files,
    _review_nudge_files,
)
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from tests.test_factory import FakeHerdr, _make_stub_jev  # noqa: E402

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-kpi-env-")
    base = Path(_TEST_ENV_TMPDIR.name)
    overrides = {
        "FACTORY_FLEET_CONFIG": str(base / "fleet.json"),
        "FACTORY_PROACTIVE_CONFIG": str(base / "proactive.json"),
        "FACTORY_KUBE_WATCH_CONFIG": str(base / "kube-watch.json"),
        "FACTORY_WIKI_CONFIG": str(base / "wiki.json"),
        "FACTORY_EXPERIMENTS_CONFIG": str(base / "experiments.json"),
        "FACTORY_JEV_ACTIVE_GATES": "none",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": str(base / "xdg-config"),
    }
    _TEST_ENV_PATCH = mock.patch.dict(os.environ, overrides)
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


def _git(wt: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(wt),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "linroot")
    _git(root, "config", "user.email", "nevalions@gmail.com")
    (root / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-m", "chore: initial commit")
    return _git(root, "rev-parse", "HEAD")


def _touch_candidate(wt: Path) -> None:
    (wt / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")


class TestChecksJsonEmptyGuard(unittest.TestCase):
    """A1: empty checks must never produce all_passed=True."""

    def _freeze(self, checks):
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a1-") as td:
            wt = Path(td) / "repo"
            base_sha = _init_repo(wt)
            _touch_candidate(wt)
            frozen = freeze_candidate(wt, base_sha, checks=checks)
            checks_doc = read_json(factory_dir(wt) / "checks.json")
            return frozen, checks_doc

    def test_empty_checks_are_missing_not_passed(self) -> None:
        _, checks_doc = self._freeze([])
        self.assertIsNotNone(checks_doc)
        self.assertEqual(checks_doc["checks"], [])
        self.assertFalse(checks_doc["all_passed"])
        self.assertTrue(checks_doc["checks_missing"])

    def test_none_checks_are_missing_not_passed(self) -> None:
        _, checks_doc = self._freeze(None)
        self.assertIsNotNone(checks_doc)
        self.assertEqual(checks_doc["checks"], [])
        self.assertFalse(checks_doc["all_passed"])
        self.assertTrue(checks_doc["checks_missing"])

    def test_passing_checks_are_passed_and_present(self) -> None:
        _, checks_doc = self._freeze([{"command": "true", "exit_code": 0}])
        self.assertIsNotNone(checks_doc)
        self.assertTrue(checks_doc["all_passed"])
        self.assertFalse(checks_doc["checks_missing"])

    def test_failing_checks_are_not_passed_but_present(self) -> None:
        _, checks_doc = self._freeze([{"command": "false", "exit_code": 1}])
        self.assertIsNotNone(checks_doc)
        self.assertFalse(checks_doc["all_passed"])
        self.assertFalse(checks_doc["checks_missing"])


class TestPreflightReadyForReviewGuard(unittest.TestCase):
    """A2: ready_for_review requires checks_count > 0 and all checks passing."""

    def _preflight(self, checks, *, write_artifact: bool = True):
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a2-") as td:
            wt = Path(td) / "repo"
            base_sha = _init_repo(wt)
            _touch_candidate(wt)
            freeze_candidate(wt, base_sha, checks=checks)
            preflight = preflight_candidate(wt, expected_sha=None, base_branch="main", write_artifact=write_artifact)
            on_disk = read_json(factory_dir(wt) / "preflight.json") if write_artifact else None
            return preflight, on_disk

    def test_empty_checks_not_ready_and_surface_count_zero(self) -> None:
        pf, on_disk = self._preflight([])
        self.assertTrue(pf["sha_consistent"])
        self.assertEqual(pf["checks_count"], 0)
        self.assertTrue(pf["checks_missing"])
        self.assertFalse(pf["all_checks_passed"])
        self.assertFalse(pf["ready_for_review"])
        self.assertIsNotNone(on_disk)
        self.assertEqual(on_disk["checks_count"], 0)
        self.assertTrue(on_disk["checks_missing"])
        self.assertFalse(on_disk["ready_for_review"])

    def test_failing_checks_not_ready(self) -> None:
        pf, on_disk = self._preflight([{"command": "false", "exit_code": 1}])
        self.assertEqual(pf["checks_count"], 1)
        self.assertFalse(pf["checks_missing"])
        self.assertFalse(pf["all_checks_passed"])
        self.assertFalse(pf["ready_for_review"])
        self.assertFalse(on_disk["ready_for_review"])

    def test_passing_checks_ready(self) -> None:
        pf, _ = self._preflight([{"command": "true", "exit_code": 0}])
        self.assertEqual(pf["checks_count"], 1)
        self.assertFalse(pf["checks_missing"])
        self.assertTrue(pf["all_checks_passed"])
        self.assertTrue(pf["ready_for_review"])

    def test_stale_vacuously_passed_checks_doc_still_not_ready(self) -> None:
        """A checks.json written by the pre-A1 code path (all_passed vacuously true
        for an empty list) must not make an empty-checks candidate review-ready."""
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a2-legacy-") as td:
            wt = Path(td) / "repo"
            base_sha = _init_repo(wt)
            _touch_candidate(wt)
            freeze_candidate(wt, base_sha, checks=[])
            # Simulate the legacy artifact: no checks_missing key, all_passed=True.
            fdir = factory_dir(wt)
            write_json(
                fdir / "checks.json",
                {
                    "candidate_sha256": read_json(fdir / "candidate.json")["candidate_sha256"],
                    "checks": [],
                    "all_passed": True,
                },
            )
            pf = preflight_candidate(wt, write_artifact=False)
            self.assertEqual(pf["checks_count"], 0)
            self.assertTrue(pf["checks_missing"])
            self.assertFalse(pf["ready_for_review"])
            # The legacy doc keeps all_passed=True, but the empty checks list must
            # still veto ready_for_review on its own.
            self.assertTrue(pf["all_checks_passed"])


def _init_disposable_repo(root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True)

    root.mkdir(parents=True, exist_ok=True)
    git("init", "-b", "main")
    git("config", "user.name", "linroot")
    git("config", "user.email", "nevalions@gmail.com")
    (root / "AGENTS.md").write_text("This repo has no CI, intentionally.\n", encoding="utf-8")
    (root / ".gitignore").write_text(".env.local\n.factory/\n", encoding="utf-8")
    (root / ".worktreeinclude").write_text(".env.local\n", encoding="utf-8")
    (root / ".env.local").write_text("DEV_PORT=0\n", encoding="utf-8")
    (root / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    git("add", "AGENTS.md", ".gitignore", ".worktreeinclude", "app.py")
    git("commit", "-m", "chore: initial commit")


def _agent_prompt_calls(herdr: FakeHerdr, target: str, contains: str) -> list[str]:
    prompts: list[str] = []
    for call in herdr.calls:
        if call[0] != "agent_prompt":
            continue
        _target, text = call[1]
        if _target == target and contains in text:
            prompts.append(text)
    return prompts


class TestChecksRejectedGate(unittest.TestCase):
    """A3: candidates with missing/failing checks are never submitted to review."""

    def _setup(self, td: Path):
        repo = td / "repo"
        wt_dir = td / "worktrees"
        _init_disposable_repo(repo)
        jev, sink = _make_stub_jev({})
        herdr = FakeHerdr()
        ledger = FactoryLedger(db_path=td / "state.db")
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            jev=FactoryJevRouter(jev_client=jev, sink=sink),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        lane = ctl.spawn(repo, "a3-1", title="Fix greet", worktree_base_dir=wt_dir)
        fdir = factory_dir(lane.worktree_path)
        (fdir / "plan.md").write_text("# Plan\nFix greet return value.\n", encoding="utf-8")
        ctl.process_all()
        return ctl, ledger, herdr, lane, fdir

    def test_failing_checks_rejected_keep_implement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a3-") as td:
            ctl, ledger, herdr, lane, fdir = self._setup(Path(td))
            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "false", "exit_code": 1}]})
            ctl.process_all()

            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "implement")
            self.assertEqual(cur.status, "RUN")
            self.assertEqual(cur.repair_rounds, 0)
            self.assertFalse((fdir / "review_submission.json").exists())

            rejected = read_json(fdir / "checks_rejected.json")
            self.assertIsNotNone(rejected)
            self.assertFalse(rejected["checks_missing"])
            self.assertEqual(rejected["failed_checks"], ["false"])

            transitions = ledger.list_events(lane_id=lane.lane_id, kind="stage_transition")
            self.assertTrue(any(e.payload.get("reason") == "checks_rejected" for e in transitions))

            nudges = _agent_prompt_calls(herdr, _agent_name("build", lane.lane_id), "fix_checks")
            self.assertEqual(len(nudges), 1)
            self.assertIn(str(fdir / "checks.json"), nudges[0])

    def test_checks_rejected_clears_when_passed_and_retriggers_next_round(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a3-round2-") as td:
            ctl, ledger, herdr, lane, fdir = self._setup(Path(td))
            wt = Path(lane.worktree_path)
            (wt / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "false", "exit_code": 1}]})
            ctl.process_all()
            self.assertTrue((fdir / "checks_rejected.json").is_file())

            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "review")
            self.assertFalse((fdir / "checks_rejected.json").exists())

            sha1 = ledger.get_lane(lane.lane_id).last_candidate_sha
            (fdir / "review.md").write_text(
                f"candidate_sha256: {sha1}\nVERDICT: FIX\n## Required Defects\n- [KEY-1] Need change\n",
                encoding="utf-8",
            )
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "implement")
            self.assertEqual(ledger.get_lane(lane.lane_id).repair_rounds, 1)

            (wt / "app.py").write_text("def greet():\n    return 'world2'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "false", "exit_code": 1}]})
            ctl.process_all()
            rejected = read_json(fdir / "checks_rejected.json")
            self.assertIsNotNone(rejected)
            self.assertEqual(rejected["repair_rounds"], 1)
            self.assertEqual(len(_agent_prompt_calls(herdr, _agent_name("build", lane.lane_id), "fix_checks")), 2)

    def test_missing_checks_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a3-empty-") as td:
            ctl, ledger, herdr, lane, fdir = self._setup(Path(td))
            write_json(fdir / "candidate.json", {"checks": []})
            ctl.process_all()

            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "implement")
            self.assertEqual(cur.repair_rounds, 0)
            self.assertFalse((fdir / "review_submission.json").exists())

            rejected = read_json(fdir / "checks_rejected.json")
            self.assertIsNotNone(rejected)
            self.assertTrue(rejected["checks_missing"])
            self.assertEqual(rejected["failed_checks"], [])


class TestReviewFormatErrorHandling(unittest.TestCase):
    """A4: unkeyed FIX verdicts re-nudge the brain without burning repair rounds."""

    def _to_review(self, td: Path):
        repo = td / "repo"
        wt_dir = td / "worktrees"
        _init_disposable_repo(repo)
        jev, sink = _make_stub_jev({})
        herdr = FakeHerdr()
        ledger = FactoryLedger(db_path=td / "state.db")
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            jev=FactoryJevRouter(jev_client=jev, sink=sink),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        lane = ctl.spawn(repo, "a4-1", title="Fix greet", worktree_base_dir=wt_dir)
        fdir = factory_dir(lane.worktree_path)
        (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
        ctl.process_all()
        (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")
        write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
        ctl.process_all()
        return ctl, ledger, herdr, lane, fdir

    def _write_unkeyed_fix(self, fdir: Path, sha: str) -> None:
        (fdir / "review.md").write_text(
            f"candidate_sha256: {sha}\nVERDICT: FIX\n## Required Defects\n- Fix the return value\n",
            encoding="utf-8",
        )

    def test_unkeyed_fix_renudges_then_falls_back_to_key_generic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a4-") as td:
            ctl, ledger, herdr, lane, fdir = self._to_review(Path(td))
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "review")
            sha = ledger.get_lane(lane.lane_id).last_candidate_sha

            self._write_unkeyed_fix(fdir, sha)
            ctl.process_all()
            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "review")
            self.assertEqual(cur.repair_rounds, 0)
            self.assertEqual(read_json(fdir / "review.format_error.json")["format_retries"], 1)

            ctl.process_all()
            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "review")
            self.assertEqual(cur.repair_rounds, 0)
            self.assertEqual(read_json(fdir / "review.format_error.json")["format_retries"], 2)

            ctl.process_all()
            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "implement")
            self.assertEqual(cur.repair_rounds, 1)
            self.assertEqual(cur.finding_counts.get("KEY-GENERIC"), 1)
            self.assertEqual(read_json(fdir / "review.format_error.json")["format_retries"], 2)
            self.assertGreaterEqual(cur.ceo_wakes, 1)

            re_nudges = _agent_prompt_calls(herdr, _agent_name("brain", lane.lane_id), "re-emit review")
            self.assertEqual(len(re_nudges), 2)

    def test_review_format_error_resets_for_new_candidate_sha(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a4-reset-") as td:
            ctl, ledger, herdr, lane, fdir = self._to_review(Path(td))
            sha1 = ledger.get_lane(lane.lane_id).last_candidate_sha
            self._write_unkeyed_fix(fdir, sha1)
            ctl.process_all()
            ctl.process_all()
            self.assertEqual(read_json(fdir / "review.format_error.json")["format_retries"], 2)

            ledger.update_lane(lane.lane_id, stage="implement", status="RUN")
            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            ctl.process_all()
            self.assertFalse((fdir / "review.format_error.json").exists())
            sha2 = ledger.get_lane(lane.lane_id).last_candidate_sha
            self.assertNotEqual(sha1, sha2)

            self._write_unkeyed_fix(fdir, sha2)
            ctl.process_all()
            fmt = read_json(fdir / "review.format_error.json")
            self.assertEqual(fmt["candidate_sha256"], sha2)
            self.assertEqual(fmt["format_retries"], 1)


class TestNudgeFileLists(unittest.TestCase):
    """A5/A6: review and repair nudges reference plan.md, checks.json and adversarial.md."""

    def test_review_nudge_includes_core_files_and_adversarial_when_present(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a5-") as td:
            fdir = Path(td)
            refs = _review_nudge_files(fdir)
            for name in ("preflight.json", "plan.md", "checks.json", "diff.patch"):
                self.assertIn(str(fdir / name), refs)
            self.assertNotIn("adversarial.md", refs)

            (fdir / "adversarial.md").write_text("# adv\n", encoding="utf-8")
            refs = _review_nudge_files(fdir)
            self.assertIn(str(fdir / "adversarial.md"), refs)

    def test_repair_nudge_includes_plan_review_checks_and_adversarial(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a6-") as td:
            fdir = Path(td)
            refs = _repair_nudge_files(fdir)
            for name in ("plan.md", "review.md", "checks.json"):
                self.assertIn(str(fdir / name), refs)
            self.assertNotIn("adversarial.md", refs)

            (fdir / "adversarial.md").write_text("# adv\n", encoding="utf-8")
            refs = _repair_nudge_files(fdir)
            self.assertIn(str(fdir / "adversarial.md"), refs)


class TestNudgeIntegration(unittest.TestCase):
    """A5/A6: emitted review and repair prompts reference the expanded file set."""

    def test_review_and_repair_prompts_reference_plan_and_checks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a56-") as td:
            repo = Path(td) / "repo"
            wt_dir = Path(td) / "worktrees"
            _init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=Path(td) / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            lane = ctl.spawn(repo, "a56-1", title="Fix greet", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)
            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()
            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            ctl.process_all()

            review_prompts = _agent_prompt_calls(herdr, _agent_name("brain", lane.lane_id), " review")
            self.assertTrue(review_prompts)
            review_prompt = review_prompts[-1]
            for name in ("preflight.json", "plan.md", "checks.json", "diff.patch"):
                self.assertIn(str(fdir / name), review_prompt)

            cur = ledger.get_lane(lane.lane_id)
            (fdir / "review.md").write_text(
                f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: FIX\n- [KEY-1] Add usage line\n",
                encoding="utf-8",
            )
            ctl.process_all()

            repair_prompts = _agent_prompt_calls(herdr, _agent_name("build", lane.lane_id), " repair")
            self.assertTrue(repair_prompts)
            repair_prompt = repair_prompts[-1]
            for name in ("plan.md", "review.md", "checks.json"):
                self.assertIn(str(fdir / name), repair_prompt)


if __name__ == "__main__":
    unittest.main()
