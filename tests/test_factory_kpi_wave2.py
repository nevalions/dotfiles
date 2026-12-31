"""Regression tests for the Factory KPI wave-2 controller/prompt changes.

A7: spinner/status pane lines must never be classified as blocked; the
    blocked wake_key must embed the pane id and an excerpt hash.
A9: review/defect artifacts are archived to ``<state>/factory/archive/<lane_id>/``
    before the worktree is removed.
D1': review_verdict events carry ``code_fix``/``process_fix``/``keyed`` flags and
    stats decomposes ``code-fix-first-pass`` alongside raw first-pass.
B5: the CEO prompt instructs reading 40 pane lines and ignoring spinner/status
    excerpts before any escalation.
"""

from __future__ import annotations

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

from lib.artifacts import factory_dir, read_json, write_json  # noqa: E402
from lib.controller import (  # noqa: E402
    ARCHIVE_ARTIFACT_NAMES,
    FactoryController,
    _agent_name,
    _archive_lane_artifacts,
    _is_genuine_pane_block,
    _review_fix_flags,
)
from lib.dashboard import is_spinner_or_status_line, summarize_blocked_pane_output  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.stats import _compute_first_pass_decomposition, compute_stats  # noqa: E402
from tests.test_factory import FakeHerdr, _make_stub_jev  # noqa: E402

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-kpi-wave2-env-")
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
        "XDG_STATE_HOME": str(base / "xdg-state"),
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


def _init_disposable_repo(root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True)

    root.mkdir(parents=True, exist_ok=True)
    git("init", "-b", "main")
    git("config", "user.name", "linroot")
    git("config", "user.email", "nevalions@gmail.com")
    (root / ".gitignore").write_text(".env.local\n.factory/\n", encoding="utf-8")
    (root / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    git("add", ".gitignore", "app.py")
    git("commit", "-m", "chore: initial commit")


def _make_ctl(base: Path, *, herdr: FakeHerdr | None = None, dry_run: bool = True):
    jev, sink = _make_stub_jev({})
    herdr = herdr or FakeHerdr()
    ledger = FactoryLedger(db_path=base / "state.db")
    ctl = FactoryController(
        ledger=ledger,
        herdr=herdr,
        jev=FactoryJevRouter(jev_client=jev, sink=sink),
        prompts_dir=PROMPTS_DIR,
        dry_run=dry_run,
    )
    return ctl, ledger, herdr


class SpinnerHerdr(FakeHerdr):
    """Fake Herdr whose agent_read returns only spinner/status lines."""

    def agent_read(self, target: str, lines: int = 80) -> str:
        self.calls.append(("agent_read", (target, lines), {}))
        return "⠾ Editing files...\n↑/↓ Navigate · tab Amend…\n"


class TestSpinnerStatusLineDetection(unittest.TestCase):
    def test_spinner_lines_are_detected(self) -> None:
        self.assertTrue(is_spinner_or_status_line("⠾ Editing files..."))
        self.assertTrue(is_spinner_or_status_line("↑/↓ Navigate · tab Amend…"))
        self.assertTrue(is_spinner_or_status_line("↑/↓ navigate · tab amend"))
        self.assertTrue(is_spinner_or_status_line("ctrl+o to expand"))
        self.assertTrue(is_spinner_or_status_line("shift+tab to cycle"))
        self.assertTrue(is_spinner_or_status_line("esc to cancel"))
        self.assertTrue(is_spinner_or_status_line("Thinking..."))
        self.assertTrue(is_spinner_or_status_line("Working on the plan"))

    def test_real_prompt_lines_are_not_spinners(self) -> None:
        self.assertFalse(is_spinner_or_status_line("Requesting permission for: git push"))
        self.assertFalse(is_spinner_or_status_line("command: factory-ctl agent prompt build-1"))
        self.assertFalse(is_spinner_or_status_line("Requesting permission for: printf 'a\\x1b[31mb\\t'"))

    def test_summarize_drops_spinner_only_output(self) -> None:
        summary = summarize_blocked_pane_output("⠾ Editing files...\n↑/↓ Navigate · tab Amend…")
        self.assertEqual(summary, "")

    def test_summarize_keeps_permission_prompt(self) -> None:
        raw = "Requesting permission for:\ncommand: factory-ctl agent prompt build-1\n⠾ Editing files..."
        summary = summarize_blocked_pane_output(raw)
        self.assertIn("Requesting permission for:", summary)
        self.assertNotIn("Editing files", summary)

    def test_summarize_keeps_escaped_control_approval_prompt(self) -> None:
        raw = "Requesting permission for: printf 'a\\x1b[31mb\\t'\n↑/↓ navigate · tab amend\nesc to cancel"
        summary = summarize_blocked_pane_output(raw)
        self.assertIn("printf 'a\\x1b[31mb\\t'", summary)
        self.assertNotIn("tab amend", summary)

    def test_summarize_empty_still_returns_fallback(self) -> None:
        self.assertEqual(summarize_blocked_pane_output("──\n>\n[hc] foo", fallback="fallback"), "fallback")


class TestGenuinePaneBlockClassification(unittest.TestCase):
    def test_spinner_output_is_not_genuine(self) -> None:
        self.assertFalse(_is_genuine_pane_block(None, "⠾ Editing files..."))

    def test_permission_kind_is_genuine_even_with_spinner(self) -> None:
        self.assertTrue(_is_genuine_pane_block("permission", "⠾ Editing files..."))

    def test_prompt_marker_is_genuine(self) -> None:
        self.assertTrue(_is_genuine_pane_block(None, "Requesting permission for: git push"))

    def test_empty_output_preserves_conservative_default(self) -> None:
        self.assertTrue(_is_genuine_pane_block(None, ""))
        self.assertTrue(_is_genuine_pane_block(None, None))


class TestReviewFixFlags(unittest.TestCase):
    def test_code_fix_when_sha_changed(self) -> None:
        self.assertEqual(_review_fix_flags("abc123", "def456"), (True, False))

    def test_process_fix_when_sha_unchanged(self) -> None:
        self.assertEqual(_review_fix_flags("abc123", "abc123"), (False, True))

    def test_none_when_no_prior_candidate(self) -> None:
        self.assertEqual(_review_fix_flags(None, "abc123"), (None, None))
        self.assertEqual(_review_fix_flags("", "abc123"), (None, None))


class TestBlockedPaneClassification(unittest.TestCase):
    def test_spinner_blocked_pane_stays_quiet(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a7-spin-") as td:
            base = Path(td)
            repo = base / "repo"
            _init_disposable_repo(repo)
            ctl, ledger, herdr = _make_ctl(base, herdr=SpinnerHerdr(), dry_run=True)
            lane = ctl.spawn(repo, "spin-1", title="Fix greet", worktree_base_dir=base / "wt")
            ledger.update_lane(lane.lane_id, stage="implement", status="RUN")
            cur = ledger.get_lane(lane.lane_id)
            assert cur is not None

            ctl.dry_run = False
            updated = ctl.process_lane(cur, agent_statuses={cur.build_pane: "blocked"})
            self.assertEqual(updated.status, "RUN")
            self.assertEqual(updated.ceo_wakes, 0)

    def test_is_genuine_pane_block_keeps_interactive_prompts_vs_spinners(self) -> None:
        from lib.controller import _is_genuine_pane_block

        self.assertTrue(_is_genuine_pane_block(None, "Overwrite config? [y/n]"))
        self.assertFalse(_is_genuine_pane_block(None, "⠋ Working..."))
        self.assertFalse(_is_genuine_pane_block(None, "Editing files... | Working..."))
        self.assertTrue(_is_genuine_pane_block(None, "Run this command?\n1. Yes, allow once\nWorking..."))

    def test_plan_stage_ignores_spinner_only_blocked_pane(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a7-plan-") as td:
            base = Path(td)
            repo = base / "repo"
            _init_disposable_repo(repo)
            ctl, ledger, herdr = _make_ctl(base, dry_run=False)
            herdr.agent_read = lambda *_a, **_kw: "⠋ Working...\n↑/↓ Navigate · tab Amend\n"
            lane = ctl.spawn(repo, "spin-plan", title="Fix app.py greet", worktree_base_dir=base / "wt")
            cur = ledger.get_lane(lane.lane_id)
            assert cur is not None

            updated = ctl.process_lane(cur, agent_statuses={cur.brain_pane: "blocked"})
            self.assertEqual(updated.stage, "plan")
            self.assertEqual(updated.status, "RUN")
            self.assertEqual(updated.ceo_wakes, 0)

    def test_blocked_pane_wake_key_includes_pane_id_and_excerpt_hash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a7-key-") as td:
            base = Path(td)
            repo = base / "repo"
            _init_disposable_repo(repo)
            ctl, ledger, herdr = _make_ctl(base, dry_run=True)
            lane = ctl.spawn(repo, "blk-1", title="Fix greet", worktree_base_dir=base / "wt")
            ledger.update_lane(lane.lane_id, stage="implement", status="RUN")
            cur = ledger.get_lane(lane.lane_id)
            assert cur is not None

            updated = ctl.process_lane(cur, agent_statuses={cur.build_pane: "blocked"})
            self.assertEqual(updated.status, "NEEDS_CEO")
            self.assertTrue(
                (updated.last_ceo_wake_key or "").startswith(
                    f"block:implement:herdr_pane_blocked:build-{cur.lane_id}:"
                )
            )
            # Identical state re-processed must not re-wake.
            again = ctl.process_lane(ledger.get_lane(cur.lane_id) or cur, agent_statuses={cur.build_pane: "blocked"})
            self.assertEqual(again.ceo_wakes, 1)


class TestArchiveLaneArtifacts(unittest.TestCase):
    def test_archive_copies_artifacts_to_state_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a9-unit-") as td:
            fdir = Path(td) / ".factory"
            fdir.mkdir()
            for name in ARCHIVE_ARTIFACT_NAMES:
                (fdir / name).write_text(f"content-{name}", encoding="utf-8")
            (fdir / "task.json").write_text("{}", encoding="utf-8")

            archive_path = _archive_lane_artifacts(fdir, "lane-1")
            self.assertIsNotNone(archive_path)
            archive_dir = Path(archive_path)
            self.assertTrue(archive_dir.is_dir())
            for name in ARCHIVE_ARTIFACT_NAMES:
                self.assertEqual((archive_dir / name).read_text(encoding="utf-8"), f"content-{name}")
            self.assertFalse((archive_dir / "task.json").exists())

    def test_teardown_archives_before_worktree_removal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-a9-") as td:
            base = Path(td)
            repo = base / "repo"
            _init_disposable_repo(repo)
            ctl, ledger, herdr = _make_ctl(base, dry_run=True)
            lane = ctl.spawn(repo, "arch-1", title="Fix greet", worktree_base_dir=base / "wt")
            fdir = factory_dir(lane.worktree_path)
            for name in ARCHIVE_ARTIFACT_NAMES:
                (fdir / name).write_text(f"content-{name}", encoding="utf-8")

            archive_dir = Path(os.environ["XDG_STATE_HOME"]) / "factory" / "archive" / lane.lane_id
            result = ctl._teardown_lane_workspace_and_worktree(lane, strict=False)
            self.assertTrue(result["worktree_removed"])
            for name in ARCHIVE_ARTIFACT_NAMES:
                self.assertTrue((archive_dir / name).is_file(), name)
                self.assertEqual((archive_dir / name).read_text(encoding="utf-8"), f"content-{name}")
            self.assertFalse(fdir.exists())


class TestReviewEventFlags(unittest.TestCase):
    def _to_review(self, td: Path):
        repo = td / "repo"
        _init_disposable_repo(repo)
        ctl, ledger, herdr = _make_ctl(td, dry_run=True)
        lane = ctl.spawn(repo, "rev-1", title="Fix greet", worktree_base_dir=td / "wt")
        fdir = factory_dir(lane.worktree_path)
        (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
        ctl.process_all()
        (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'world'\n", encoding="utf-8")
        write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
        ctl.process_all()
        return ctl, ledger, herdr, lane, fdir

    def test_keyed_fix_event_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-d1-fix-") as td:
            ctl, ledger, herdr, lane, fdir = self._to_review(Path(td))
            sha = ledger.get_lane(lane.lane_id).last_candidate_sha
            (fdir / "review.md").write_text(
                f"candidate_sha256: {sha}\nVERDICT: FIX\n## Required Defects\n- [KEY-1] Fix return value\n",
                encoding="utf-8",
            )
            ctl.process_all()
            fixes = [
                e
                for e in ledger.list_events(lane_id=lane.lane_id, kind="review_verdict")
                if e.payload.get("verdict") == "FIX"
            ]
            self.assertTrue(fixes)
            self.assertTrue(fixes[0].payload["keyed"])
            self.assertIsNone(fixes[0].payload["code_fix"])
            self.assertIsNone(fixes[0].payload["process_fix"])

    def test_unkeyed_fix_event_flags_keyed_false(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-d1-unkeyed-") as td:
            ctl, ledger, herdr, lane, fdir = self._to_review(Path(td))
            sha = ledger.get_lane(lane.lane_id).last_candidate_sha
            (fdir / "review.md").write_text(
                f"candidate_sha256: {sha}\nVERDICT: FIX\n## Required Defects\n- Fix the return value\n",
                encoding="utf-8",
            )
            ctl.process_all()
            fixes = [
                e
                for e in ledger.list_events(lane_id=lane.lane_id, kind="review_verdict")
                if e.payload.get("verdict") == "FIX"
            ]
            self.assertTrue(fixes)
            self.assertFalse(fixes[0].payload["keyed"])
            self.assertTrue(fixes[0].payload.get("format_error"))

    def test_pass_event_records_process_fix_when_sha_unchanged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-d1-pass-") as td:
            ctl, ledger, herdr, lane, fdir = self._to_review(Path(td))
            sha = ledger.get_lane(lane.lane_id).last_candidate_sha
            ledger.update_lane(lane.lane_id, repair_rounds=1)
            write_json(
                fdir / "review_submission.json",
                {"candidate_sha256": sha, "prev_candidate_sha256": sha, "checks_sha256": "x"},
            )
            (fdir / "review.md").write_text(f"candidate_sha256: {sha}\nVERDICT: PASS\n", encoding="utf-8")
            ctl.process_all()
            passes = [
                e
                for e in ledger.list_events(lane_id=lane.lane_id, kind="review_verdict")
                if e.payload.get("verdict") == "PASS"
            ]
            self.assertEqual(len(passes), 1)
            self.assertTrue(passes[0].payload["process_fix"])
            self.assertFalse(passes[0].payload["code_fix"])


class TestFirstPassDecomposition(unittest.TestCase):
    def _make_lane(self, ledger: FactoryLedger, lane_id: str) -> None:
        ledger.create_lane(
            lane_id=lane_id,
            issue_id=f"{lane_id}-issue",
            repo_root="/repo",
            repo_name="repo",
            worktree_path=f"/worktrees/{lane_id}",
            branch=f"factory/{lane_id}",
            base_branch="main",
            base_sha="sha",
            delivery_mode="pr",
            delivery_style="direct",
            lane_count=2,
            builder_model="model",
        )

    def test_decomposition_counts_true_pass_process_fix_and_code_fix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-d1-stats-") as td:
            ledger = FactoryLedger(db_path=Path(td) / "state.db")
            for lid in ("a", "b", "c"):
                self._make_lane(ledger, lid)
            ledger.update_lane("a", first_pass_accept=1)
            ledger.update_lane("b", first_pass_accept=0)
            ledger.update_lane("c", first_pass_accept=0)

            ledger.record_event("review_verdict", {"verdict": "PASS", "first_pass_accept": True}, lane_id="a")
            ledger.record_event("review_verdict", {"verdict": "FIX"}, lane_id="b")
            ledger.record_event("review_verdict", {"verdict": "PASS", "process_fix": True}, lane_id="b")
            ledger.record_event("review_verdict", {"verdict": "FIX"}, lane_id="c")
            ledger.record_event("review_verdict", {"verdict": "PASS", "code_fix": True}, lane_id="c")

            lanes = ledger.list_lanes()
            decomp = _compute_first_pass_decomposition(ledger, lanes, {"a", "b", "c"})
            self.assertEqual(decomp["true_pass"], 1)
            self.assertEqual(decomp["process_fix_only"], 1)
            self.assertEqual(decomp["code_fix_required"], 1)
            self.assertEqual(decomp["code_fix_first_pass"], 2)
            self.assertEqual(decomp["code_fix_first_pass_rate"], round(2 / 3, 4))

            report = compute_stats(ledger, include_jev=False)
            fp = report["summary"]["first_pass"]
            self.assertEqual(fp["eligible"], 3)
            self.assertEqual(fp["accepted"], 1)
            self.assertEqual(fp["code_fix_first_pass"], 2)
            self.assertEqual(fp["code_fix_first_pass_rate"], round(2 / 3, 4))
            self.assertEqual(fp["true_pass"], 1)
            self.assertEqual(fp["process_fix_only"], 1)
            self.assertEqual(fp["code_fix_required"], 1)

    def test_decomposition_multi_round_same_vs_changed_sha_without_flags(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-kpi-d1-sha-") as td:
            ledger = FactoryLedger(db_path=Path(td) / "state.db")
            for lid in ("same", "changed", "empty"):
                self._make_lane(ledger, lid)
                ledger.update_lane(lid, first_pass_accept=0)

            ledger.record_event("review_verdict", {"verdict": "FIX", "candidate_sha256": "sha-1"}, lane_id="same")
            ledger.record_event("review_verdict", {"verdict": "PASS", "candidate_sha256": "sha-1"}, lane_id="same")

            ledger.record_event("review_verdict", {"verdict": "FIX", "candidate_sha256": "sha-a"}, lane_id="changed")
            ledger.record_event("review_verdict", {"verdict": "FIX", "candidate_sha256": "sha-a"}, lane_id="changed")
            ledger.record_event("review_verdict", {"verdict": "PASS", "candidate_sha256": "sha-b", "process_fix": True}, lane_id="changed")

            lanes = ledger.list_lanes()
            decomp = _compute_first_pass_decomposition(ledger, lanes, {"same", "changed", "empty"})
            self.assertEqual(decomp["true_pass"], 0)
            self.assertEqual(decomp["process_fix_only"], 1)
            self.assertEqual(decomp["code_fix_required"], 2)


class TestCeoPromptInstruction(unittest.TestCase):
    def test_ceo_prompt_requires_reading_40_lines_and_ignoring_spinners(self) -> None:
        text = (PROMPTS_DIR / "ceo.md").read_text(encoding="utf-8")
        self.assertIn("--lines 40", text)
        self.assertIn("exact command awaiting approval", text)
        self.assertIn("spinner/status line", text)
        self.assertIn("Editing files...", text)
        self.assertIn("Navigate · tab Amend", text)


if __name__ == "__main__":
    unittest.main()
