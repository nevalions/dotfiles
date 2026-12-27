"""Offline unit tests for portfolio-sync Tier-B branch allocation, deliver-pr overrides, and pr_ci_passed handoff."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parent.parent
FACTORY_CFG = DOTFILES_ROOT / "factory" / ".config" / "factory"
PROMPTS_DIR = FACTORY_CFG / "prompts"

if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))
if str(DOTFILES_ROOT) not in sys.path:
    sys.path.insert(0, str(DOTFILES_ROOT))

from lib import artifacts  # noqa: E402
from lib.artifacts import (  # noqa: E402
    factory_dir,
    freeze_candidate,
    push_feature_branch,
    read_json,
    validate_feature_branch_name,
    write_json,
)
from lib.controller import (  # noqa: E402
    FactoryController,
    extract_merge_mode_hint,
    extract_requested_branch_hint,
)
from lib.forgejo_pr import deliver_pr  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.portfolio_sync_runner import _build_narrative_bead_description  # noqa: E402
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    ProactiveConfig,
    ProactiveTickPlan,
    execute_proactive_plan,
)
from tests.test_factory import FakeHerdr, _make_stub_jev  # noqa: E402
from tests.test_portfolio_sync_runner import _FakeForgejoClient  # noqa: E402


class _LiveFakeHerdr(FakeHerdr):
    def is_inside_herdr(self) -> bool:
        return True


def _init_git_repo(repo: Path, *, with_origin: bool = False) -> Path | None:
    origin: Path | None = None
    if with_origin:
        origin = repo.parent / f"{repo.name}-origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    if origin is not None:
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
    return origin


def _make_controller(base: Path) -> tuple[FactoryController, FactoryLedger, _LiveFakeHerdr]:
    jev, sink = _make_stub_jev({})
    herdr = _LiveFakeHerdr()
    ledger = FactoryLedger(db_path=base / "state.db")
    ctl = FactoryController(
        ledger=ledger,
        herdr=herdr,
        jev=FactoryJevRouter(jev_client=jev, sink=sink),
        prompts_dir=PROMPTS_DIR,
        max_lanes=8,
        dry_run=False,
    )
    ctl.up(hq_cwd=base / "hq")
    return ctl, ledger, herdr


def _commit_and_freeze(wt: Path, base_sha: str, filename: str = "note.txt", content: str = "change\n") -> str:
    (wt / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", filename], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", f"update {filename}"], check=True, capture_output=True)
    frozen = freeze_candidate(wt, base_sha, checks=[{"command": "true", "exit_code": 0}])
    return str(frozen["candidate_sha256"])


def _commit_and_pass(wt: Path, base_sha: str, filename: str = "note.txt", content: str = "change\n") -> str:
    cand_sha = _commit_and_freeze(wt, base_sha, filename=filename, content=content)
    (factory_dir(wt) / "review.md").write_text(
        f"candidate_sha256: {cand_sha}\nVERDICT: PASS\n",
        encoding="utf-8",
    )
    return cand_sha


class TestBranchValidationAndHintParsers(unittest.TestCase):
    def test_validate_feature_branch_name_accepts_valid_and_rejects_invalid(self) -> None:
        self.assertEqual(validate_feature_branch_name("factory/dotfiles-445"), "factory/dotfiles-445")
        self.assertEqual(validate_feature_branch_name("portfolio-sync/2026-12-27"), "portfolio-sync/2026-12-27")
        self.assertEqual(validate_feature_branch_name("  feat/v1.2-ok  "), "feat/v1.2-ok")

        invalid_cases = [
            "",
            "   ",
            "main",
            "master",
            "-bad",
            "/leading-slash",
            "trailing-slash/",
            ".leading-dot",
            "trailing-dot.",
            "a//b",
            "a..b",
            "a:b",
            "a@{0}",
            "has space",
            "has\ttab",
            "has\nnewline",
            "ctrl\x01char",
            "tilde~1",
            "caret^1",
            "quest?",
            "star*",
            "brack[0",
            "back\\slash",
            "branch.lock",
            "dir/branch.lock",
            "dir/.hidden",
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_feature_branch_name(bad)

        with self.assertRaises(ValueError):
            validate_feature_branch_name("release-base", base_branch="release-base")

    def test_extract_requested_branch_hint(self) -> None:
        desc = _build_narrative_bead_description(
            {"asOfDate": "2026-12-27", "deltas": {"commitDelta": 5}, "narrativeEntries": []},
            Path("/tmp/digest.json"),
        )
        self.assertEqual(
            extract_requested_branch_hint(
                title="portfolio-sync: narrative update (2026-12-27)",
                body=desc,
                labels=("auto-factory", "portfolio-sync"),
            ),
            "portfolio-sync/2026-12-27",
        )
        self.assertEqual(
            extract_requested_branch_hint(body="factory_branch: `feat/custom-1`"),
            "feat/custom-1",
        )
        self.assertEqual(
            extract_requested_branch_hint(body="- `factory_branch: portfolio-sync/2026-12-28`"),
            "portfolio-sync/2026-12-28",
        )
        self.assertEqual(
            extract_requested_branch_hint(
                title="Routine update",
                body="Push to portfolio-sync/2026-12-29-hotfix for Wall 4.",
                labels=("portfolio-sync",),
            ),
            "portfolio-sync/2026-12-29-hotfix",
        )
        self.assertEqual(
            extract_requested_branch_hint(
                title="portfolio-sync: narrative update (2026-12-30)",
                body="No explicit branch line",
                labels=(),
            ),
            "portfolio-sync/2026-12-30",
        )
        self.assertIsNone(
            extract_requested_branch_hint(
                title="Normal bugfix",
                body="Mentions portfolio-sync/2026-12-27 in prose",
                labels=("bug",),
            )
        )
        self.assertIsNone(extract_requested_branch_hint(body="factory_branch: main"))
        self.assertIsNone(extract_requested_branch_hint(body="factory_branch: bad..ref"))

    def test_extract_merge_mode_hint(self) -> None:
        self.assertEqual(extract_merge_mode_hint(body="merge_mode: review_pr"), "review_pr")
        self.assertEqual(extract_merge_mode_hint(body="- `merge_mode: review_pr`: hold"), "review_pr")
        self.assertEqual(extract_merge_mode_hint(body="MERGE_MODE: `REVIEW_PR`"), "review_pr")
        self.assertIsNone(extract_merge_mode_hint(body="merge_mode: auto_merge"))
        self.assertIsNone(extract_merge_mode_hint(body="normal task body"))


class TestSpawnPortfolioBranchAndMergeMode(unittest.TestCase):
    def test_spawn_portfolio_sync_uses_wall4_branch_and_collision_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "portfolio"
            _init_git_repo(repo, with_origin=True)
            ctl, _ledger, _herdr = _make_controller(base)
            desc = _build_narrative_bead_description(
                {"asOfDate": "2026-12-27", "deltas": {"commitDelta": 10}, "narrativeEntries": []},
                base / "digest.json",
            )
            lane1 = ctl.spawn(
                repo,
                "portfolio-4dd",
                title="portfolio-sync: narrative update (2026-12-27)",
                body=desc,
                labels=("auto-factory", "portfolio-sync"),
                worktree_base_dir=base / "wts",
                use_herdr_worktree=False,
            )
            self.assertEqual(lane1.branch, "portfolio-sync/2026-12-27")
            task1 = read_json(factory_dir(Path(lane1.worktree_path)) / "task.json") or {}
            self.assertEqual(task1.get("branch"), "portfolio-sync/2026-12-27")
            self.assertEqual(task1.get("merge_mode"), "review_pr")
            self.assertEqual(task1.get("delivery_mode"), "deliver")
            self.assertEqual(lane1.pipeline_meta.get("merge_mode"), "review_pr")

            lane2 = ctl.spawn(
                repo,
                "portfolio-5mr",
                title="portfolio-sync: narrative update (2026-12-27)",
                body=desc,
                labels=("auto-factory", "portfolio-sync"),
                worktree_base_dir=base / "wts",
                use_herdr_worktree=False,
            )
            self.assertEqual(lane2.branch, "portfolio-sync/2026-12-27-2")

            normal = ctl.spawn(
                repo,
                "portfolio-9zz",
                title="Fix typo in README",
                body="Simple fix",
                labels=("bug",),
                worktree_base_dir=base / "wts",
                use_herdr_worktree=False,
            )
            self.assertEqual(normal.branch, "factory/portfolio-9zz")
            task_n = read_json(factory_dir(Path(normal.worktree_path)) / "task.json") or {}
            self.assertNotIn("merge_mode", task_n)

            explicit = ctl.spawn(
                repo,
                "portfolio-8yy",
                title="Custom branch task",
                body="Simple fix",
                branch="custom/override-1",
                worktree_base_dir=base / "wts",
                use_herdr_worktree=False,
            )
            self.assertEqual(explicit.branch, "custom/override-1")

            with self.assertRaises(ValueError):
                ctl.spawn(
                    repo,
                    "portfolio-bad",
                    title="Bad branch",
                    branch="main",
                    worktree_base_dir=base / "wts",
                    use_herdr_worktree=False,
                )

    def test_proactive_execute_plan_spawns_portfolio_sync_with_wall4_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "portfolio"
            _init_git_repo(repo, with_origin=True)
            ctl, ledger, _herdr = _make_controller(base)
            desc = _build_narrative_bead_description(
                {"asOfDate": "2026-12-27", "deltas": {"commitDelta": 7}, "narrativeEntries": []},
                base / "digest.json",
            )
            cand = ProactiveCandidate(
                issue_id="portfolio-bj3",
                title="portfolio-sync: narrative update (2026-12-27)",
                priority=2,
                status="open",
                repo="portfolio",
                repo_path=str(repo),
                labels=("auto-factory", "portfolio-sync"),
                issue_type="task",
                description=desc,
            )
            plan = ProactiveTickPlan(spawn_actions=(cand,))
            cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=2)
            res = execute_proactive_plan(
                plan,
                ledger=ledger,
                cfg=cfg,
                spawn_local_fn=lambda repo_p, issue_id: ctl.spawn(
                    repo_p,
                    issue_id,
                    title=cand.title,
                    body=cand.description,
                    labels=cand.labels,
                    worktree_base_dir=base / "wts",
                    use_herdr_worktree=False,
                ).to_dict(),
                preflight_admission=False,
            )
            self.assertEqual(len(res["spawned"]), 1)
            lane = ctl.find_lane("portfolio-bj3", repo_root=repo)
            self.assertIsNotNone(lane)
            assert lane is not None
            self.assertEqual(lane.branch, "portfolio-sync/2026-12-27")
            task = read_json(factory_dir(Path(lane.worktree_path)) / "task.json") or {}
            self.assertEqual(task.get("merge_mode"), "review_pr")


class TestDeliverPrOverridesAndLeaseSafety(unittest.TestCase):
    def _setup_lane(
        self,
        base: Path,
        *,
        task_branch: str = "factory/portfolio-4dd",
        checked_out_branch: str | None = None,
        merge_mode: str = "",
        delivery_mode: str = "deliver",
    ) -> tuple[Path, Path, Path, str]:
        repo = base / "portfolio"
        origin = _init_git_repo(repo, with_origin=True)
        assert origin is not None
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "main"], text=True).strip()
        wt = base / "wt-lane"
        co_branch = checked_out_branch or task_branch
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", co_branch, str(wt), base_sha],
            check=True,
            capture_output=True,
        )
        task_doc: dict[str, Any] = {
            "lane_id": "portfolio-4dd",
            "issue_id": "portfolio-4dd",
            "repo_root": str(repo),
            "repo_name": "portfolio",
            "branch": task_branch,
            "base_branch": "main",
            "base_sha": base_sha,
            "delivery_mode": delivery_mode,
            "repo_policy": {"delivery_style": "pr_ci", "default_branch": "main"},
        }
        if merge_mode:
            task_doc["merge_mode"] = merge_mode
        write_json(factory_dir(wt) / "task.json", task_doc)
        return origin, repo, wt, base_sha

    def test_deliver_pr_explicit_branch_override_and_mismatch_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            origin, repo, wt, base_sha = self._setup_lane(
                base,
                task_branch="factory/portfolio-4dd",
                checked_out_branch="factory/portfolio-4dd",
            )
            _commit_and_pass(wt, base_sha)
            client = _FakeForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "success", "statuses": [{"context": "validate", "status": "success"}]}]

            res = deliver_pr(
                wt,
                branch="portfolio-sync/2026-12-27",
                no_merge=True,
                client=client,
                repo_slug="nevalions/portfolio",
                appear_timeout=1.0,
                checks_timeout=5.0,
                poll_interval=0.01,
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res["status"], "pr_ci_passed")
            self.assertEqual(res["source_branch"], "portfolio-sync/2026-12-27")
            self.assertEqual(client.create_calls[0]["head"], "portfolio-sync/2026-12-27")
            self.assertEqual(client.merge_calls, [])
            remote_sha = subprocess.check_output(
                ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/portfolio-sync/2026-12-27"],
                text=True,
            ).strip()
            local_sha = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(remote_sha, local_sha)

            subprocess.run(["git", "-C", str(wt), "checkout", "-b", "portfolio-sync/2026-12-27"], check=True, capture_output=True)
            with self.assertRaisesRegex(RuntimeError, "does not match task branch"):
                deliver_pr(
                    wt,
                    client=client,
                    repo_slug="nevalions/portfolio",
                    log_fn=lambda _m: None,
                )

    def test_deliver_pr_review_pr_holds_merge_approve_merges_and_already_merged(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            origin, repo, wt, base_sha = self._setup_lane(
                base,
                task_branch="portfolio-sync/2026-12-27",
                merge_mode="review_pr",
            )
            _commit_and_pass(wt, base_sha)
            client = _FakeForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "success", "statuses": [{"context": "validate", "status": "success"}]}]

            with self.assertRaises(ValueError):
                deliver_pr(wt, no_merge=True, approve_merge=True, client=client, repo_slug="nevalions/portfolio")

            res_hold = deliver_pr(
                wt,
                client=client,
                repo_slug="nevalions/portfolio",
                appear_timeout=1.0,
                checks_timeout=5.0,
                poll_interval=0.01,
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res_hold["status"], "pr_ci_passed")
            self.assertEqual(res_hold["merge_mode"], "review_pr")
            self.assertEqual(client.merge_calls, [])

            res_approved = deliver_pr(
                wt,
                approve_merge=True,
                client=client,
                repo_slug="nevalions/portfolio",
                appear_timeout=1.0,
                checks_timeout=5.0,
                poll_interval=0.01,
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res_approved["status"], "delivered")
            self.assertEqual(len(client.merge_calls), 1)

            res_already = deliver_pr(
                wt,
                client=client,
                repo_slug="nevalions/portfolio",
                appear_timeout=1.0,
                checks_timeout=5.0,
                poll_interval=0.01,
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res_already["status"], "delivered")
            self.assertTrue(res_already.get("already_merged"))

    def test_push_feature_branch_force_with_lease_prefix_guard(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_git(_wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if len(calls) == 1:
                return subprocess.CompletedProcess(["git", *args], 1, "", "! [rejected] non-fast-forward")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        with mock.patch.object(artifacts, "_git", side_effect=fake_git):
            used = push_feature_branch(
                Path("/tmp/wt"),
                remote="origin",
                lane_branch="portfolio-sync/2026-12-27",
                base_branch="main",
                allow_force_with_lease=True,
                push_ref="HEAD:refs/heads/portfolio-sync/2026-12-27",
                sleep_fn=lambda _s: None,
            )
        self.assertTrue(used)
        self.assertEqual(
            calls,
            [
                ("push", "origin", "HEAD:refs/heads/portfolio-sync/2026-12-27"),
                ("push", "--force-with-lease", "origin", "HEAD:refs/heads/portfolio-sync/2026-12-27"),
            ],
        )

        for disallowed in ("main", "other/branch", "portfolio-sync/"):
            calls.clear()
            with mock.patch.object(artifacts, "_git", side_effect=fake_git):
                with self.assertRaises(RuntimeError):
                    push_feature_branch(
                        Path("/tmp/wt"),
                        remote="origin",
                        lane_branch=disallowed,
                        base_branch="main",
                        allow_force_with_lease=True,
                        sleep_fn=lambda _s: None,
                    )
            self.assertEqual(len(calls), 1)


class TestPrCiPassedControllerLifecycle(unittest.TestCase):
    def _setup_deliver_lane(self, base: Path) -> tuple[FactoryController, FactoryLedger, _LiveFakeHerdr, Any, str]:
        repo = base / "portfolio"
        _init_git_repo(repo, with_origin=True)
        ctl, ledger, herdr = _make_controller(base)
        desc = _build_narrative_bead_description(
            {"asOfDate": "2026-12-27", "deltas": {"commitDelta": 5}, "narrativeEntries": []},
            base / "digest.json",
        )
        lane = ctl.spawn(
            repo,
            "portfolio-4dd",
            title="portfolio-sync: narrative update (2026-12-27)",
            body=desc,
            labels=("auto-factory", "portfolio-sync"),
            worktree_base_dir=base / "wts",
            use_herdr_worktree=False,
        )
        wt = Path(lane.worktree_path)
        cand_sha = _commit_and_pass(wt, lane.base_sha)
        lane = ledger.update_lane(
            lane.lane_id,
            stage="deliver",
            status="RUN",
            last_candidate_sha=cand_sha,
            build_pane=lane.build_pane or "t-build",
        )
        delivery_doc = {
            "status": "pr_ci_passed",
            "mode": "deliver",
            "delivery_style": "pr_ci",
            "remote": "origin",
            "branch": lane.branch,
            "base_branch": "main",
            "source_branch": lane.branch,
            "source_sha": "abcdef1234567890",
            "commit_sha": "abcdef1234567890",
            "candidate_sha256": cand_sha,
            "pr_number": 99,
            "pr_url": "https://git.butakov.su/nevalions/portfolio/pulls/99",
            "ci_state": "success",
            "merge_mode": "review_pr",
        }
        write_json(factory_dir(wt) / "delivery.json", delivery_doc)
        return ctl, ledger, herdr, lane, cand_sha

    def test_pr_ci_passed_holds_needs_user_dedupes_alert_skips_watchdog_and_blocker_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            ctl, ledger, herdr, lane, cand_sha = self._setup_deliver_lane(base)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            self.assertTrue(ctl._stage_artifact_ready_for_transition(lane, fdir))

            updated = ctl.process_lane(lane, agent_statuses={lane.build_pane: "idle"})
            self.assertEqual(updated.status, "NEEDS_USER")
            self.assertIn("PR #99", updated.blocker_summary or "")
            self.assertEqual(updated.human_escalations, 1)
            self.assertIsNone(updated.failure_category)

            alerts = ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].source, "ceo_notify")
            self.assertIn("https://git.butakov.su/nevalions/portfolio/pulls/99", alerts[0].body or "")
            self.assertIn("--approve-merge", alerts[0].body or "")
            pr_events = ledger.list_events(lane_id=lane.lane_id, kind="pr_review_ready")
            self.assertEqual(len(pr_events), 1)
            notif_calls = [c for c in herdr.calls if c[0] == "notification_show"]
            self.assertEqual(len(notif_calls), 1)

            ctl._lane_idle_since[lane.lane_id] = (updated.updated_at, time.monotonic() - 9999)
            with mock.patch.dict(os.environ, {"FACTORY_STALE_IDLE_SECONDS": "1"}):
                tick2 = ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={lane.build_pane: "working"})
            self.assertEqual(tick2.status, "NEEDS_USER")
            self.assertEqual(tick2.updated_at, updated.updated_at)
            self.assertEqual(tick2.last_ceo_wake_at, updated.last_ceo_wake_at)
            self.assertEqual(tick2.human_escalations, 1)
            self.assertEqual(len([c for c in herdr.calls if c[0] == "notification_show"]), 1)
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)
            self.assertEqual(ledger.list_events(lane_id=lane.lane_id, kind="blocker_cleared"), [])
            self.assertEqual(ledger.list_events(lane_id=lane.lane_id, kind="stale_idle"), [])

            ctl.record_escalation("Manual PR approval reminder", lane_id=lane.lane_id)
            after_adv = ctl.advance_lane(str(wt))
            self.assertIsNotNone(after_adv)
            assert after_adv is not None
            self.assertEqual(after_adv.status, "NEEDS_USER")
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)

            delivery = read_json(fdir / "delivery.json") or {}
            delivery["status"] = "delivered"
            delivery["merge_commit_sha"] = "deadbeef1234"
            write_json(fdir / "delivery.json", delivery)
            delivered_lane = ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={lane.build_pane: "idle"})
            self.assertEqual(delivered_lane.stage, "closeout")
            self.assertEqual(delivered_lane.status, "RUN")
            self.assertEqual(ledger.list_alerts(open_only=True, lane_id=lane.lane_id), [])

    def test_pr_ci_passed_new_candidate_resubmits_to_review_and_resolves_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            ctl, ledger, _herdr, lane, _cand_sha = self._setup_deliver_lane(base)
            wt = Path(lane.worktree_path)

            held = ctl.process_lane(lane, agent_statuses={lane.build_pane: "idle"})
            self.assertEqual(held.status, "NEEDS_USER")
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)

            _commit_and_freeze(wt, lane.base_sha, filename="second.txt", content="v2\n")
            next_lane = ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={lane.build_pane: "idle"})
            self.assertEqual(next_lane.stage, "review")
            self.assertEqual(next_lane.status, "RUN")
            self.assertEqual(ledger.list_alerts(open_only=True, lane_id=lane.lane_id), [])

    def test_pr_ci_passed_preserves_prior_escalation_alert_while_build_working(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            ctl, ledger, _herdr, lane, _cand_sha = self._setup_deliver_lane(base)
            wt = Path(lane.worktree_path)

            ctl.record_escalation("PR #99 waiting for operator review", lane_id=lane.lane_id)
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)

            after_first = ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={lane.build_pane: "working"})
            self.assertEqual(after_first.status, "NEEDS_USER")
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)
            self.assertEqual(ledger.list_events(lane_id=lane.lane_id, kind="blocker_cleared"), [])

            with mock.patch.object(
                ctl,
                "_collect_herdr_agent_state",
                return_value=({lane.build_pane: "working"}, None, None),
            ):
                after_adv = ctl.advance_lane(str(wt))
            self.assertIsNotNone(after_adv)
            assert after_adv is not None
            self.assertEqual(after_adv.status, "NEEDS_USER")
            self.assertEqual(after_adv.updated_at, after_first.updated_at)
            self.assertEqual(after_adv.last_ceo_wake_at, after_first.last_ceo_wake_at)
            self.assertEqual(len(ledger.list_alerts(open_only=True, lane_id=lane.lane_id)), 1)
            self.assertEqual(ledger.list_events(lane_id=lane.lane_id, kind="blocker_cleared"), [])


if __name__ == "__main__":
    unittest.main()
