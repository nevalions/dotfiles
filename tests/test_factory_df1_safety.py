"""Regression tests for DF-1 / DF-2 safety patches.

DF-1 (data loss): delivery/cleanup chain must not delete unmerged work.

  test_deliver_nonsquash_refuses_unmerged_lane
      deliver_push(squash=False) must refuse (RuntimeError, no push, no
      delivery.json) when the lane HEAD is not an ancestor of base_branch.

  test_cleanup_hard_gate_unmerged_head
      _process_done_cleanup must not teardown when the worktree HEAD is not
      present on origin/<base>, even if the forged delivery.json claims a base
      SHA and the cleanup auditor returns APPROVE.

  test_teardown_retains_without_base_sha
      teardown defaults require_unmodified_head=True and refuses to delete when
      base_sha is empty.

DF-2 (lane permission deny-list): rule-matcher unit tests over the expanded
rule set.

  test_plus_refspec_denied
  test_git_clean_denied
"""

from __future__ import annotations

import json
import os
import re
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
    deliver_push,
    factory_dir,
    freeze_candidate,
    read_json,
    write_json,
)
from lib.controller import (  # noqa: E402
    FactoryController,
    GIT_LANE_HARD_DENY_RULES,
)
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from tests.test_factory import FakeHerdr, _make_stub_jev  # noqa: E402

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: Any = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-df1-env-")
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


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(base: Path) -> tuple[Path, Path, Path]:
    """Create a bare origin plus a demo clone; return (origin, repo, wt_dir)."""
    origin = base / "origin.git"
    repo = base / "demo"
    wt_dir = base / "worktrees"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")
    return origin, repo, wt_dir


def _make_controller(db_path: Path) -> tuple[FactoryController, FactoryLedger]:
    jev, sink = _make_stub_jev({
        "is_delivery_verified_on_remote": 0.95,
        "is_closeout_and_bead_complete": 0.94,
        "has_uncommitted_or_unmerged_work_at_risk": 0.03,
    })
    herdr = FakeHerdr()
    ledger = FactoryLedger(db_path=db_path)
    ctl = FactoryController(
        ledger=ledger,
        herdr=herdr,
        jev=FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"cleanup_ready": True}),
        prompts_dir=PROMPTS_DIR,
        dry_run=True,
    )
    return ctl, ledger


def _matches_rule(rule: str, cmd: str) -> bool:
    if rule.startswith("command(regex:") and rule.endswith(")"):
        pattern = rule[len("command(regex:") : -1]
        return re.fullmatch(pattern, cmd) is not None
    if rule.startswith("command(") and rule.endswith(")"):
        prefix = rule[len("command(") : -1]
        return cmd == prefix or cmd.startswith(prefix + " ")
    return False


def _is_denied(cmd: str, rules: tuple[str, ...] = GIT_LANE_HARD_DENY_RULES) -> bool:
    return any(_matches_rule(rule, cmd) for rule in rules)


class TestDf1DeliverNonSquashRefusesUnmergedLane(unittest.TestCase):
    def test_deliver_nonsquash_refuses_unmerged_lane(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-deliver-") as td:
            base = Path(td)
            origin, repo, wt_dir = _init_repo_with_origin(base)
            base_sha = _git(repo, "rev-parse", "HEAD")

            ctl, _ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-1", title="Unmerged lane", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: unmerged")

            frozen = freeze_candidate(wt, lane.base_sha, checks=[{"command": "true", "exit_code": 0}])
            (fdir / "review.md").write_text(
                f"candidate_sha256: {frozen['candidate_sha256']}\nVERDICT: PASS\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(RuntimeError, "not an ancestor"):
                deliver_push(wt)

            self.assertFalse((fdir / "delivery.json").exists())
            self.assertEqual(_git(repo, "rev-parse", f"origin/main"), base_sha)


class TestDf1CleanupHardGateUnmergedHead(unittest.TestCase):
    def test_cleanup_hard_gate_unmerged_head(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-cleanup-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)

            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-2", title="Forged delivery", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: unmerged head")

            # Forged delivery: delivered + remote_verified, but commit_sha is just
            # the base SHA (trivially on origin) while the lane HEAD is ahead.
            write_json(
                fdir / "delivery.json",
                {"status": "delivered", "remote_verified": True, "commit_sha": lane.base_sha},
            )
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            ctl.cleanup_auditor = lambda *_a, **_kw: {
                "model": "gemini-4-hydrogen-high",
                "verdict": "APPROVE",
                "reason": "auditor_approved",
                "transient": False,
            }
            with mock.patch.object(ctl, "cleanup") as cleanup_spy:
                result = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))

            cleanup_spy.assert_not_called()
            self.assertEqual(result.status, "DONE")
            self.assertTrue(wt.exists())
            audit_doc = read_json(fdir / "cleanup_audit.json")
            self.assertIsNotNone(audit_doc)
            self.assertEqual(audit_doc["verdict"], "HOLD")
            self.assertIn("hard_gate", audit_doc["reason"])


class TestDf1TeardownRetainsWithoutBaseSha(unittest.TestCase):
    def test_teardown_retains_without_base_sha(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-teardown-") as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD")

            wt = base / "wt"
            _git(repo, "worktree", "add", "-b", "factory/x", str(wt), base_sha)

            ledger = FactoryLedger(db_path=base / "state.db")
            lane = ledger.create_lane(
                lane_id="df1-3",
                issue_id="df1-3",
                repo_root=str(repo),
                repo_name="demo",
                worktree_path=str(wt),
                branch="factory/x",
                base_branch="main",
                base_sha="",
                delivery_mode="deliver",
                delivery_style="local_squash_no_ci",
                lane_count=1,
                builder_model="gemini-4-hydrogen-medium",
            )
            ctl = FactoryController(ledger=ledger, herdr=FakeHerdr(), prompts_dir=PROMPTS_DIR, dry_run=True)

            res = ctl._teardown_lane_workspace_and_worktree(lane, strict=False)
            self.assertEqual(res["retained_reason"], "missing_base_sha")
            self.assertFalse(res["worktree_removed"])
            self.assertFalse(res["branch_deleted"])
            self.assertTrue(wt.exists())
            self.assertEqual(
                _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/factory/x"),
                base_sha,
            )


class TestDf2PlusRefspecDenied(unittest.TestCase):
    def test_plus_refspec_denied(self) -> None:
        for cmd in (
            "git push origin +factory/x",
            "git push +factory/x",
            "git push origin +refs/heads/factory/x:refs/heads/factory/x",
        ):
            self.assertTrue(_is_denied(cmd), f"expected deny: {cmd}")
        self.assertFalse(_is_denied("git push origin factory/x"))


class TestDf2GitCleanDenied(unittest.TestCase):
    def test_git_clean_denied(self) -> None:
        for cmd in (
            "git clean",
            "git clean -f",
            "git clean -fd",
            "git clean -fdx",
            "git clean -xdf",
        ):
            self.assertTrue(_is_denied(cmd), f"expected deny: {cmd}")
        for cmd in (
            "git clean -n",
            "git clean --dry-run",
        ):
            self.assertFalse(_is_denied(cmd), f"expected non-deny: {cmd}")


class TestDf1SafetyA10BrainNotDowngraded(unittest.TestCase):
    def test_gate1_keeps_strong_brain_without_validation_commands(self) -> None:
        from lib.jev_questions import MODEL_BRAIN, MODEL_BRAIN_FAST, MODEL_BRAIN_STANDARD

        jev_mech, sink_mech = _make_stub_jev({
            "is_mechanical_edit": 0.92,
            "needs_deep_architecture_reasoning": 0.05,
            "needs_multi_slice_orchestration": 0.05,
            "touches_high_risk_area": 0.05,
        })
        r_mech = FactoryJevRouter(jev_client=jev_mech, sink=sink_mech, active_gates={"intake": True}).gate1_intake(
            issue_id="a10-mech", title="Bump version pin", body="", repo_name="demo",
            computed={"validation_commands": []},
        )
        self.assertEqual(r_mech.decision["brain_model"], MODEL_BRAIN)

        jev_std, sink_std = _make_stub_jev({
            "is_mechanical_edit": 0.15,
            "needs_deep_architecture_reasoning": 0.10,
            "needs_multi_slice_orchestration": 0.05,
            "touches_high_risk_area": 0.05,
        })
        r_std = FactoryJevRouter(jev_client=jev_std, sink=sink_std, active_gates={"intake": True}).gate1_intake(
            issue_id="a10-std", title="Add CLI flag", body="", repo_name="demo",
            computed={"validation_commands": []},
        )
        self.assertEqual(r_std.decision["brain_model"], MODEL_BRAIN)

        # With validation commands present, the downgrade still applies.
        jev_has, sink_has = _make_stub_jev({
            "is_mechanical_edit": 0.92,
            "needs_deep_architecture_reasoning": 0.05,
            "needs_multi_slice_orchestration": 0.05,
            "touches_high_risk_area": 0.05,
        })
        r_has = FactoryJevRouter(jev_client=jev_has, sink=sink_has, active_gates={"intake": True}).gate1_intake(
            issue_id="a10-has", title="Bump version pin", body="", repo_name="demo",
            computed={"validation_commands": ["python3 validate.py"]},
        )
        self.assertEqual(r_has.decision["brain_model"], MODEL_BRAIN_FAST)
        self.assertNotEqual(r_has.decision["brain_model"], MODEL_BRAIN_STANDARD)


class TestDf1SafetyC1BriefQuality(unittest.TestCase):
    def test_compute_brief_quality_vague_vs_concrete(self) -> None:
        from lib.controller import _compute_brief_quality

        self.assertFalse(_compute_brief_quality("work on ux-ui", "implement search templates"))
        self.assertFalse(_compute_brief_quality("", "it must have its own tab with good ux-ui for crud"))
        self.assertTrue(_compute_brief_quality(
            "Update cryptography",
            "Bump cryptography in llm/image/security-requirements.txt and verify tests pass",
        ))

    def test_spawn_writes_brief_quality_to_task_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-brief-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)
            ctl, _ledger = _make_controller(base / "state.db")

            lane_vague = ctl.spawn(
                repo, "c1-vague", title="work on ux-ui", body="implement search templates",
                worktree_base_dir=wt_dir,
            )
            task_vague = read_json(factory_dir(Path(lane_vague.worktree_path)) / "task.json")
            self.assertIs(task_vague["brief_quality"], False)

            lane_concrete = ctl.spawn(
                repo, "c1-concrete",
                title="Update cryptography",
                body="Bump cryptography in llm/image/security-requirements.txt and verify tests pass",
                worktree_base_dir=wt_dir,
            )
            task_concrete = read_json(factory_dir(Path(lane_concrete.worktree_path)) / "task.json")
            self.assertIs(task_concrete["brief_quality"], True)


class TestDf1SafetyC2CurrentPinLine(unittest.TestCase):
    def test_version_freshness_description_includes_current_pin(self) -> None:
        from lib.kube_watch import WatchSignal, _format_bead_description

        signal = WatchSignal(
            fingerprint="kube-alert:bay:AppVersionOutdated:default:renovate",
            source_type="version_freshness",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root="/tmp/kube-lvl47",
            title="[kube/bay] renovate 44.17.3 -> 44.17.5",
            summary="renovate 44.17.3 -> 44.17.5",
            severity="warning",
            priority=2,
            base_sha="abc123456789",
            payload={"target": "renovate"},
        )
        description, _acceptance = _format_bead_description(
            signal,
            triage_action="propose",
            jev_meta=None,
            flash_text="",
            flash_model="",
        )
        self.assertIn("Current pin: `renovate:44.17.3` at `abc12345`", description)


class TestDf1CleanupSquashAndHardGate(unittest.TestCase):
    def test_cleanup_allows_verified_squash_delivery_after_deliver_push(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-squash-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)
            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-sq", title="Squash lane", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: squash me")
            frozen = freeze_candidate(wt, lane.base_sha, checks=[{"command": "true", "exit_code": 0}])
            (fdir / "review.md").write_text(
                f"candidate_sha256: {frozen['candidate_sha256']}\nVERDICT: PASS\n",
                encoding="utf-8",
            )
            delivery = deliver_push(wt, squash=True)
            self.assertTrue(delivery["squash"])
            self.assertEqual(delivery["source_sha"], _git(wt, "rev-parse", "HEAD"))

            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            audits: list[dict[str, Any]] = []

            def approve_auditor(_wt: Path, *, summary: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                audits.append(summary)
                return {"model": "gemini-4-hydrogen-high", "verdict": "APPROVE", "reason": "ok", "transient": False}

            ctl.cleanup_auditor = approve_auditor
            result = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))

            self.assertEqual(len(audits), 1)
            self.assertTrue(audits[0]["head_contained_on_remote"])
            self.assertTrue(audits[0]["squash_delivered"])
            self.assertFalse(audits[0]["worktree_head_ancestor_of_origin_base"])
            self.assertEqual(result.status, "CLEANED")
            self.assertFalse(wt.exists())

    def test_cleanup_hard_gate_skips_auditor_and_wakes_ceo_on_forged_delivery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-forged-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)
            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-fg", title="Forged squash", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: unmerged")
            write_json(
                fdir / "delivery.json",
                {"status": "delivered", "remote_verified": True, "commit_sha": lane.base_sha, "squash": True},
            )
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            auditor_calls = 0

            def should_not_run(*_a: Any, **_kw: Any) -> dict[str, Any]:
                nonlocal auditor_calls
                auditor_calls += 1
                return {"verdict": "APPROVE"}

            ctl.cleanup_auditor = should_not_run
            result = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertEqual(auditor_calls, 0)
            self.assertEqual(result.status, "DONE")
            self.assertEqual(result.ceo_wakes, 1)
            self.assertTrue(wt.exists())
            self.assertIn("hard_gate:", (read_json(fdir / "cleanup_audit.json") or {})["reason"])

    def test_cleanup_transient_git_fetch_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-fetchfail-") as td:
            base = Path(td)
            origin, repo, wt_dir = _init_repo_with_origin(base)
            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-ff", title="Fetch fail", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)
            head_sha = _git(wt, "rev-parse", "HEAD")
            write_json(fdir / "delivery.json", {"status": "delivered", "remote_verified": True, "commit_sha": head_sha})
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            _git(repo, "remote", "set-url", "origin", str(base / "missing-origin.git"))
            auditor_calls = 0
            ctl.cleanup_auditor = lambda *_a, **_kw: (auditor_calls := auditor_calls + 1) and {"verdict": "APPROVE"}

            result = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertEqual(auditor_calls, 0)
            self.assertEqual(result.status, "DONE")
            audit_doc = read_json(fdir / "cleanup_audit.json")
            self.assertTrue(audit_doc["transient"])
            self.assertTrue(audit_doc["reason"].startswith("git_fetch_failed"))
            self.assertIn("cleanup_retry (1/", result.blocker_summary or "")

    def test_cleanup_allows_minimal_delivery_json_on_server_pr_ship_lane(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-server-ship-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)
            (repo / "scripts").mkdir(parents=True, exist_ok=True)
            (repo / "scripts" / "ship.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            _git(repo, "add", "scripts/ship.sh")
            _git(repo, "commit", "-m", "chore: add ship.sh")
            _git(repo, "push", "origin", "main")
            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-ss", title="Server PR ship", worktree_base_dir=wt_dir)
            self.assertEqual(lane.delivery_style, "server_pr_ship")
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 42\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: squash on server")
            head_sha = _git(wt, "rev-parse", "HEAD")

            # Simulate Forgejo server squash-merge onto origin/main while worktree HEAD stays unmerged.
            _git(repo, "merge", "--squash", head_sha)
            _git(repo, "commit", "-m", "feat: squash on server (#1)")
            squash_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "origin", "main")

            # Minimal delivery.json without squash/delivery_style/source_sha (matches legacy builder output).
            write_json(
                fdir / "delivery.json",
                {"status": "delivered", "commit_sha": squash_sha, "remote_verified": True},
            )
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            audits: list[dict[str, Any]] = []

            def approve_auditor(_wt: Path, *, summary: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                audits.append(summary)
                return {"model": "gemini-4-hydrogen-high", "verdict": "APPROVE", "reason": "ok", "transient": False}

            ctl.cleanup_auditor = approve_auditor
            result = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))

            self.assertEqual(len(audits), 1)
            self.assertEqual(audits[0]["delivery_style"], "server_pr_ship")
            self.assertTrue(audits[0]["squash_delivered"])
            self.assertTrue(audits[0]["head_contained_on_remote"])
            self.assertFalse(audits[0]["worktree_head_ancestor_of_origin_base"])
            self.assertEqual(result.status, "CLEANED")
            self.assertFalse(wt.exists())

    def test_cleanup_hard_gate_auto_invalidates_when_delivery_or_origin_updates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-df1-autoinval-") as td:
            base = Path(td)
            _origin, repo, wt_dir = _init_repo_with_origin(base)
            (repo / "scripts").mkdir(parents=True, exist_ok=True)
            (repo / "scripts" / "ship.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            _git(repo, "add", "scripts/ship.sh")
            _git(repo, "commit", "-m", "chore: add ship.sh")
            _git(repo, "push", "origin", "main")
            ctl, ledger = _make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df1-inv", title="Auto invalidate", worktree_base_dir=wt_dir)
            self.assertEqual(lane.delivery_style, "server_pr_ship")
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("x = 9\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-m", "feat: pending remote merge")
            head_sha = _git(wt, "rev-parse", "HEAD")

            # Initial delivery.json points to unpushed branch SHA -> hard_gate HOLD.
            write_json(
                fdir / "delivery.json",
                {"status": "delivered", "commit_sha": head_sha, "remote_verified": True},
            )
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            auditor_calls = 0

            def approve_auditor(*_a: Any, **_kw: Any) -> dict[str, Any]:
                nonlocal auditor_calls
                auditor_calls += 1
                return {"model": "gemini-4-hydrogen-high", "verdict": "APPROVE", "reason": "ok", "transient": False}

            ctl.cleanup_auditor = approve_auditor
            r1 = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertEqual(r1.status, "DONE")
            self.assertEqual(auditor_calls, 0)
            self.assertTrue((r1.blocker_summary or "").startswith("cleanup_hold:"))

            # Without input changes, hold stays latched.
            r2 = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertEqual(r2.status, "DONE")
            self.assertEqual(auditor_calls, 0)

            # Now squash-merge onto origin/main and update delivery.json commit_sha -> auto-invalidates and cleans.
            _git(repo, "merge", "--squash", head_sha)
            _git(repo, "commit", "-m", "feat: merged (#2)")
            squash_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "origin", "main")
            write_json(
                fdir / "delivery.json",
                {"status": "delivered", "commit_sha": squash_sha, "remote_verified": True},
            )
            r3 = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertEqual(auditor_calls, 1)
            self.assertEqual(r3.status, "CLEANED")
            self.assertFalse(wt.exists())


class TestDf2QuotedAndCleanDenyRules(unittest.TestCase):
    def test_quoted_plus_refspec_and_clean_long_flags_denied(self) -> None:
        self.assertTrue(_is_denied('git push origin "+main:main"'))
        self.assertTrue(_is_denied("git push origin '+main:main'"))
        self.assertTrue(_is_denied("git clean --force"))
        self.assertTrue(_is_denied("git clean --dry-run -f"))


class TestBriefQualityEdgeCases(unittest.TestCase):
    def test_compute_brief_quality_ignores_decimals_and_abbreviations(self) -> None:
        from lib.controller import _compute_brief_quality

        self.assertFalse(_compute_brief_quality("Improve v1.2 flow", "make ux better, e.g. faster"))


if __name__ == "__main__":
    unittest.main()
