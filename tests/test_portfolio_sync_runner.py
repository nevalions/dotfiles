"""Offline unit tests for Gate 15 portfolio_materiality, portfolio_sync_runner, deploy-targets, and timer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parent.parent
FACTORY_CFG = DOTFILES_ROOT / "factory" / ".config" / "factory"
SYSTEMD_USER_DIR = DOTFILES_ROOT / "factory" / ".config" / "systemd" / "user"

if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib import fleet  # noqa: E402
from lib.beads import BeadDetail, BeadIssue  # noqa: E402
from lib.forgejo_pr import deliver_pr  # noqa: E402
from lib.jev_questions import (  # noqa: E402
    DEFAULT_ACTIVE_GATES,
    FactoryJevRouter,
    SHADOW_COMPARE_FIELDS,
    load_jevgate,
)
from lib.ledger import FactoryLedger  # noqa: E402
from lib.portfolio_sync_runner import (  # noqa: E402
    AUTO_FACTORY_LABEL,
    PORTFOLIO_SYNC_LABEL,
    _execute_tier_a_metrics_pr,
    _find_open_sync_bead,
    run_portfolio_sync,
    verify_private_manifest,
)
from lib.releases import load_deploy_targets_config  # noqa: E402


class _FakeForgejoClient:
    def __init__(self, *, origin_git_dir: Path, base_repo: Path) -> None:
        self.origin_git_dir = origin_git_dir
        self.base_repo = base_repo
        self.pulls: dict[int, dict[str, Any]] = {}
        self.next_pr = 42
        self.status_queue: list[dict[str, Any]] = []
        self.create_calls: list[dict[str, Any]] = []
        self.merge_calls: list[dict[str, Any]] = []

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 50,
        page: int = 1,
        sort: str | None = None,
    ) -> list[dict[str, Any]]:
        return [dict(p) for p in self.pulls.values() if p.get("state") == state]

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        pr = dict(self.pulls[number])
        if pr.get("state") == "open":
            head = dict(pr.get("head") or {})
            ref = str(head.get("ref") or "")
            if ref:
                proc = subprocess.run(
                    ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{ref}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    head["sha"] = proc.stdout.strip()
                    pr["head"] = head
        return pr

    def create_pull(self, repo: str, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        self.create_calls.append({"repo": repo, "head": head, "base": base, "title": title, "body": body})
        head_sha = subprocess.check_output(
            ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{head}"],
            text=True,
        ).strip()
        num = self.next_pr
        self.next_pr += 1
        pr = {
            "number": num,
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "title": title,
            "body": body,
            "html_url": f"https://git.butakov.su/{repo}/pulls/{num}",
            "head": {"ref": head, "sha": head_sha},
            "base": {"ref": base},
            "merge_commit_sha": "",
        }
        self.pulls[num] = pr
        return dict(pr)

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str,
        message: str,
        head_commit_id: str,
        delete_branch_after_merge: bool = True,
    ) -> dict[str, Any]:
        self.merge_calls.append(
            {
                "repo": repo,
                "number": number,
                "title": title,
                "head_commit_id": head_commit_id,
                "delete_branch_after_merge": delete_branch_after_merge,
            }
        )
        pr = self.pulls[number]
        base_branch = pr["base"]["ref"]
        head_branch = pr["head"]["ref"]
        subprocess.run(["git", "fetch", "origin"], cwd=str(self.base_repo), check=True, capture_output=True)
        subprocess.run(["git", "checkout", base_branch], cwd=str(self.base_repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "merge", "--squash", f"origin/{head_branch}"],
            cwd=str(self.base_repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "commit", "-m", title], cwd=str(self.base_repo), check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", base_branch], cwd=str(self.base_repo), check=True, capture_output=True)
        merge_sha = subprocess.check_output(
            ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{base_branch}"],
            text=True,
        ).strip()
        if delete_branch_after_merge:
            subprocess.run(
                ["git", "--git-dir", str(self.origin_git_dir), "update-ref", "-d", f"refs/heads/{head_branch}"],
                check=True,
                capture_output=True,
            )
        pr["merged"] = True
        pr["state"] = "closed"
        pr["merge_commit_sha"] = merge_sha
        return {"merged": True, "sha": merge_sha}

    def get_branch_protection(self, repo: str, branch: str) -> dict[str, Any] | None:
        return None

    def get_commit_status(self, repo: str, sha: str) -> dict[str, Any]:
        if len(self.status_queue) > 1:
            return self.status_queue.pop(0)
        return self.status_queue[0] if self.status_queue else {"state": "", "statuses": []}


class _FakeAns:
    def __init__(self, value: bool | None, prob: float | None = 0.9) -> None:
        self._value = value
        self.p = prob

    def at(self, threshold: float) -> bool | None:
        if self._value is None:
            return None
        if self.p is not None and self.p < threshold:
            return None
        return self._value


class _FakeVerdict:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping
        self.ok = True
        self.meta: dict[str, Any] = {}

    def __getitem__(self, key: str) -> Any:
        return self._mapping[key]


class TestPortfolioMaterialityGate15(unittest.TestCase):
    def test_gate15_registered_in_defaults_shadow_first(self) -> None:
        self.assertIn("portfolio_materiality", DEFAULT_ACTIVE_GATES)
        self.assertFalse(DEFAULT_ACTIVE_GATES["portfolio_materiality"])
        self.assertEqual(SHADOW_COMPARE_FIELDS["portfolio_materiality"], ("action",))

    def test_gate15_three_way_truth_table_when_active(self) -> None:
        jg = load_jevgate()
        router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": True})
        sample_digest = {
            "asOfDate": "2026-12-21",
            "verdict": "candidate_narrative",
            "deltas": {"commitDelta": 80, "structuralDeltas": {"totals.jevGates": 1}},
            "narrativeEntries": [
                {
                    "date": "2026-12-21T09:00:00Z",
                    "title": "Added Gate 15 materiality router",
                    "summary": "Shipped calibrated System-1 materiality gate.",
                    "repos": ["dotfiles"],
                    "flagships": ["herdrAppFactory"],
                }
            ],
        }

        with mock.patch.object(
            router,
            "_ask",
            return_value=_FakeVerdict(
                {
                    "has_material_narrative_milestone": _FakeAns(True, 0.92),
                    "is_routine_chore_only": _FakeAns(False, 0.95),
                    "has_significant_metric_drift": _FakeAns(True, 0.88),
                }
            ),
        ):
            res = router.gate15_portfolio_materiality(sample_digest)
        self.assertTrue(res.active)
        self.assertEqual(res.decision["action"], "narrative_update")

        with mock.patch.object(
            router,
            "_ask",
            return_value=_FakeVerdict(
                {
                    "has_material_narrative_milestone": _FakeAns(False, 0.91),
                    "is_routine_chore_only": _FakeAns(True, 0.94),
                    "has_significant_metric_drift": _FakeAns(True, 0.90),
                }
            ),
        ):
            res_metrics = router.gate15_portfolio_materiality(sample_digest)
        self.assertEqual(res_metrics.decision["action"], "metrics_only")

        unsure_val = jg.Unsure(reason="unconfigured")
        with mock.patch.object(
            router,
            "_ask",
            return_value=_FakeVerdict(
                {
                    "has_material_narrative_milestone": unsure_val,
                    "is_routine_chore_only": unsure_val,
                    "has_significant_metric_drift": unsure_val,
                }
            ),
        ):
            res_unsure = router.gate15_portfolio_materiality(sample_digest)
        self.assertEqual(res_unsure.decision["action"], "skip")
        self.assertTrue(res_unsure.decision["used_fallback"])

    def test_gate15_shadow_mode_preserves_incumbent_verdict(self) -> None:
        router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": False})
        digest = {
            "asOfDate": "2026-12-21",
            "verdict": "metrics_only",
            "deltas": {"commitDelta": 65, "structuralDeltas": {}},
            "narrativeEntries": [],
        }
        res = router.gate15_portfolio_materiality(digest)
        self.assertFalse(res.active)
        self.assertEqual(res.decision["action"], "metrics_only")

    def test_gate15_shadow_fallback_when_candidate_metrics_only_and_verdict_narrative(self) -> None:
        jg = load_jevgate()
        router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": False})
        digest = {
            "asOfDate": "2026-12-21",
            "verdict": "candidate_narrative",
            "deltas": {"commitDelta": 12216, "structuralDeltas": {}},
            "narrativeEntries": [
                {
                    "date": "2026-12-21T08:00:00Z",
                    "title": "Routine maintenance log",
                    "summary": "Updated telemetry baseline counters.",
                    "repos": ["portfolio"],
                    "flagships": ["portfolio"],
                }
            ],
        }
        with mock.patch.object(
            router,
            "_ask",
            return_value=_FakeVerdict(
                {
                    "has_material_narrative_milestone": jg.Unsure(reason="uncertain_0.29"),
                    "is_routine_chore_only": _FakeAns(False, 0.81),
                    "has_significant_metric_drift": _FakeAns(True, 0.78),
                }
            ),
        ):
            res = router.gate15_portfolio_materiality(digest)
        self.assertFalse(res.active)
        self.assertEqual(res.candidate["action"], "metrics_only")
        self.assertEqual(res.decision["action"], "narrative_update")
        self.assertTrue(res.decision["used_fallback"])

    def test_gate15_active_empty_entries_skip_fast_path(self) -> None:
        router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": True})
        digest = {
            "asOfDate": "2026-12-21",
            "verdict": "skip",
            "deltas": {"commitDelta": 0, "structuralDeltas": {}},
            "narrativeEntries": [],
        }
        with mock.patch.object(router, "_ask", side_effect=AssertionError("_ask must not be called")) as ask_mock:
            res = router.gate15_portfolio_materiality(digest)
        ask_mock.assert_not_called()
        self.assertTrue(res.active)
        self.assertEqual(res.decision["action"], "skip")
        self.assertFalse(res.decision["used_fallback"])


class TestPortfolioSyncRunner(unittest.TestCase):
    def _make_manifest(self, tmp: Path, mode: int = 0o600) -> Path:
        manifest = tmp / "portfolio-manifest.yaml"
        manifest.write_text("public_named:\n  portfolio:\n    flagship_key: portfolio\n", encoding="utf-8")
        os.chmod(manifest, mode)
        return manifest

    def test_verify_private_manifest_rejects_world_readable_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            manifest = self._make_manifest(tmp, mode=0o644)
            with self.assertRaises(PermissionError):
                verify_private_manifest(manifest)

            link = tmp / "link.yaml"
            link.symlink_to(manifest)
            with self.assertRaises(PermissionError):
                verify_private_manifest(link)

            os.chmod(manifest, 0o600)
            verify_private_manifest(manifest)

    def test_if_master_skips_worker_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            cfg = home / ".config" / "factory"
            cfg.mkdir(parents=True)
            (cfg / "fleet.json").write_text(json.dumps({"role": "worker"}), encoding="utf-8")
            res = run_portfolio_sync(if_master=True, home=home)
            self.assertEqual(res["status"], "skipped_not_master")
            self.assertEqual(res["role"], "worker")

    def test_tier_b_narrative_creates_and_dedupes_bead_and_records_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            manifest = self._make_manifest(tmp, mode=0o600)
            ledger = FactoryLedger(db_path=tmp / "state.db")
            router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": False})
            digest_payload = {
                "schemaVersion": "portfolio-digest-v1",
                "asOfDate": "2026-12-21",
                "verdict": "candidate_narrative",
                "deltas": {"commitDelta": 10, "structuralDeltas": {"totals.jevGates": 1}},
                "narrativeEntries": [
                    {
                        "date": "2026-12-21T08:00:00Z",
                        "title": "New Gate 15",
                        "summary": "Added portfolio materiality gate.",
                        "repos": ["dotfiles"],
                        "flagships": ["herdrAppFactory"],
                    }
                ],
            }

            def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                out_idx = cmd.index("--output") + 1
                Path(cmd[out_idx]).write_text(json.dumps(digest_payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

            created_calls: list[dict[str, Any]] = []

            def fake_create(repo_root: Path, title: str, **kwargs: Any) -> BeadIssue:
                created_calls.append({"repo_root": repo_root, "title": title, **kwargs})
                return BeadIssue(id="portfolio-999", title=title, status="open")

            with mock.patch(
                "lib.portfolio_sync_runner.collect_local_beads",
                return_value={"issues": [], "errors": {}},
            ):
                res1 = run_portfolio_sync(
                    ledger=ledger,
                    jev_router=router,
                    manifest_path=manifest,
                    portfolio_dir=tmp / "portfolio",
                    wiki_dir=tmp / "wiki",
                    state_dir=tmp / "state",
                    run_cmd=fake_run,
                    create_bead_fn=fake_create,
                )
            self.assertEqual(res1["status"], "ok")
            self.assertEqual(res1["run"]["outcome"], "narrative_bead_created")
            self.assertEqual(res1["run"]["bead_id"], "portfolio-999")
            self.assertEqual(len(created_calls), 1)
            self.assertIn(AUTO_FACTORY_LABEL, created_calls[0]["labels"])
            self.assertIn(PORTFOLIO_SYNC_LABEL, created_calls[0]["labels"])
            self.assertIn("factory_branch: portfolio-sync/", created_calls[0]["description"])
            self.assertIn("merge_mode: review_pr", created_calls[0]["description"])

            latest_digest = tmp / "state" / "latest-digest.json"
            self.assertTrue(latest_digest.is_file())
            self.assertEqual(os.stat(latest_digest).st_mode & 0o777, 0o600)

            existing_issue = BeadIssue(id="portfolio-999", title="Scheduled narrative refresh", status="open")
            existing_detail = BeadDetail(
                id="portfolio-999",
                title="Scheduled narrative refresh",
                status="open",
                labels=(PORTFOLIO_SYNC_LABEL,),
            )
            with (
                mock.patch(
                    "lib.portfolio_sync_runner.collect_local_beads",
                    return_value={"issues": [existing_issue], "errors": {}},
                ),
                mock.patch(
                    "lib.portfolio_sync_runner.get_bead_detail",
                    return_value=(existing_detail, None),
                ),
            ):
                res2 = run_portfolio_sync(
                    ledger=ledger,
                    jev_router=router,
                    manifest_path=manifest,
                    portfolio_dir=tmp / "portfolio",
                    wiki_dir=tmp / "wiki",
                    state_dir=tmp / "state",
                    run_cmd=fake_run,
                    create_bead_fn=fake_create,
                )
            self.assertEqual(res2["run"]["outcome"], "narrative_bead_deduped")
            self.assertEqual(res2["run"]["bead_id"], "portfolio-999")
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(len(ledger.list_portfolio_sync_runs(limit=10)), 2)

    def test_find_open_sync_bead_contract_and_errors(self) -> None:
        portfolio_dir = Path("/tmp/fake-portfolio")

        title_match = BeadIssue(id="portfolio-101", title="portfolio-sync: narrative update (2026-12-21)", status="open")
        with (
            mock.patch(
                "lib.portfolio_sync_runner.collect_local_beads",
                return_value={"issues": [title_match], "errors": {}},
            ) as collect_mock,
            mock.patch("lib.portfolio_sync_runner.get_bead_detail") as detail_mock,
        ):
            self.assertEqual(_find_open_sync_bead(portfolio_dir), "portfolio-101")
        collect_mock.assert_called_once_with([portfolio_dir], use_cache=False)
        self.assertNotIn("include_closed", collect_mock.call_args.kwargs)
        detail_mock.assert_not_called()

        label_issue = BeadIssue(id="portfolio-202", title="Refresh metrics and CV", status="in_progress")
        label_detail = BeadDetail(
            id="portfolio-202",
            title="Refresh metrics and CV",
            status="in_progress",
            labels=("auto-factory", PORTFOLIO_SYNC_LABEL),
        )
        with (
            mock.patch(
                "lib.portfolio_sync_runner.collect_local_beads",
                return_value={"issues": [label_issue], "errors": {}},
            ),
            mock.patch(
                "lib.portfolio_sync_runner.get_bead_detail",
                return_value=(label_detail, None),
            ) as detail_mock,
        ):
            self.assertEqual(_find_open_sync_bead(portfolio_dir), "portfolio-202")
        detail_mock.assert_called_once_with(portfolio_dir, "portfolio-202")

        closed_issues = [
            BeadIssue(id="portfolio-1", title="portfolio-sync: closed", status="closed"),
            BeadIssue(id="portfolio-2", title="portfolio-sync: cancelled", status="cancelled"),
            BeadIssue(id="portfolio-3", title="portfolio-sync: done", status="done"),
            BeadIssue(id="portfolio-4", title="portfolio-sync: tombstone", status="tombstone"),
            BeadIssue(id="portfolio-5", title="Unrelated open bead", status="open"),
        ]
        with (
            mock.patch(
                "lib.portfolio_sync_runner.collect_local_beads",
                return_value={"issues": closed_issues, "errors": {}},
            ),
            mock.patch(
                "lib.portfolio_sync_runner.get_bead_detail",
                return_value=(
                    BeadDetail(id="portfolio-5", title="Unrelated open bead", status="open", labels=("bug",)),
                    None,
                ),
            ),
        ):
            self.assertIsNone(_find_open_sync_bead(portfolio_dir))

        with mock.patch(
            "lib.portfolio_sync_runner.collect_local_beads",
            return_value={"issues": [], "errors": {"portfolio": "dolt unavailable"}},
        ):
            with self.assertRaisesRegex(RuntimeError, "dolt unavailable"):
                _find_open_sync_bead(portfolio_dir)

    def test_tier_a_metrics_routes_to_executor_and_dry_run_skips_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            manifest = self._make_manifest(tmp, mode=0o600)
            ledger = FactoryLedger(db_path=tmp / "state.db")
            router = FactoryJevRouter(active_gates={**DEFAULT_ACTIVE_GATES, "portfolio_materiality": False})
            digest_payload = {
                "schemaVersion": "portfolio-digest-v1",
                "asOfDate": "2026-12-21",
                "verdict": "metrics_only",
                "deltas": {"commitDelta": 75, "structuralDeltas": {}},
                "narrativeEntries": [],
            }

            def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                out_idx = cmd.index("--output") + 1
                Path(cmd[out_idx]).write_text(json.dumps(digest_payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

            tier_a_calls: list[dict[str, Any]] = []

            def fake_tier_a(**kwargs: Any) -> dict[str, Any]:
                tier_a_calls.append(kwargs)
                return {"outcome": "metrics_pr_merged", "pr_url": "https://git.butakov.su/nevalions/portfolio/pulls/11"}

            res_dry = run_portfolio_sync(
                ledger=ledger,
                jev_router=router,
                manifest_path=manifest,
                portfolio_dir=tmp / "portfolio",
                state_dir=tmp / "state",
                dry_run=True,
                run_cmd=fake_run,
                tier_a_executor=fake_tier_a,
            )
            self.assertEqual(res_dry["run"]["outcome"], "dry_run_metrics_only")
            self.assertEqual(tier_a_calls, [])

            res_live = run_portfolio_sync(
                ledger=ledger,
                jev_router=router,
                manifest_path=manifest,
                portfolio_dir=tmp / "portfolio",
                state_dir=tmp / "state",
                dry_run=False,
                run_cmd=fake_run,
                tier_a_executor=fake_tier_a,
            )
            self.assertEqual(res_live["run"]["outcome"], "metrics_pr_merged")
            self.assertEqual(res_live["run"]["pr_url"], "https://git.butakov.su/nevalions/portfolio/pulls/11")
            self.assertEqual(len(tier_a_calls), 1)


class TestTierAMetricsPrIntegration(unittest.TestCase):
    def _init_portfolio_repo(
        self,
        base: Path,
        *,
        apply_script: str,
        validate_script: str,
    ) -> tuple[Path, Path, Path]:
        origin = base / "origin.git"
        repo = base / "portfolio"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "bot@example.test"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(repo), check=True, capture_output=True)

        (repo / "src" / "data").mkdir(parents=True)
        (repo / "src" / "data" / "telemetry.generated.json").write_text('{"commits": 10}\n', encoding="utf-8")
        (repo / "CV.md").write_text("# CV\ncommits: 10\n", encoding="utf-8")
        (repo / "scripts" / "portfolio_sync").mkdir(parents=True)
        (repo / "scripts" / "portfolio_sync" / "apply_metrics.py").write_text(apply_script, encoding="utf-8")
        (repo / "validate.py").write_text(validate_script, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)
        digest = base / "digest.json"
        digest.write_text('{"asOfDate":"2026-12-22"}\n', encoding="utf-8")
        return origin, repo, digest

    def _list_worktrees(self, repo: Path) -> list[str]:
        proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        )
        return [line.split(" ", 1)[1] for line in proc.stdout.splitlines() if line.startswith("worktree ")]

    def test_tier_a_happy_path_with_real_deliver_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            origin, repo, digest = self._init_portfolio_repo(
                base,
                apply_script=(
                    "from pathlib import Path\n"
                    "Path('src/data/telemetry.generated.json').write_text('{\"commits\": 20}\\n', encoding='utf-8')\n"
                ),
                validate_script=(
                    "from pathlib import Path\n"
                    "Path('CV.md').write_text('# CV\\ncommits: 20\\n', encoding='utf-8')\n"
                ),
            )
            client = _FakeForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "success", "statuses": [{"context": "validate", "status": "success"}]}]

            captured_kwargs: dict[str, Any] = {}

            def wrapped_deliver_pr(worktree: Path, **kwargs: Any) -> dict[str, Any]:
                captured_kwargs.update(kwargs)
                self.assertTrue((worktree / ".factory" / "task.json").is_file())
                self.assertTrue((worktree / ".factory" / "review.md").is_file())
                self.assertTrue((worktree / ".factory" / "preflight.json").is_file())
                self.assertIsNotNone(kwargs.get("body_file"))
                self.assertTrue(Path(kwargs["body_file"]).is_file())
                return deliver_pr(
                    worktree,
                    client=client,
                    repo_slug="nevalions/portfolio",
                    sleep_fn=lambda _: None,
                    appear_timeout=1.0,
                    checks_timeout=5.0,
                    poll_interval=0.01,
                    settle_seconds=0.0,
                    log_fn=lambda _: None,
                    **kwargs,
                )

            res = _execute_tier_a_metrics_pr(
                portfolio_dir=repo,
                digest_path=digest,
                as_of_date="2026-12-22",
                deliver_pr_fn=wrapped_deliver_pr,
            )
            self.assertEqual(res["outcome"], "metrics_pr_merged")
            self.assertEqual(res["branch"], "portfolio-sync/2026-12-22")
            self.assertEqual(res["pr_url"], "https://git.butakov.su/nevalions/portfolio/pulls/42")
            self.assertEqual(set(captured_kwargs.keys()), {"title", "body_file"})
            self.assertEqual(len(client.create_calls), 1)
            self.assertEqual(len(client.merge_calls), 1)
            merged_json = subprocess.check_output(
                ["git", "--git-dir", str(origin), "show", "main:src/data/telemetry.generated.json"],
                text=True,
            )
            self.assertIn('"commits": 20', merged_json)
            merged_cv = subprocess.check_output(
                ["git", "--git-dir", str(origin), "show", "main:CV.md"],
                text=True,
            )
            self.assertIn("commits: 20", merged_cv)
            self.assertEqual(len(self._list_worktrees(repo)), 1)

    def test_tier_a_no_diff_skips_deliver_pr_and_cleans_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            _origin, repo, digest = self._init_portfolio_repo(
                base,
                apply_script="pass\n",
                validate_script="pass\n",
            )
            deliver_mock = mock.Mock()
            res = _execute_tier_a_metrics_pr(
                portfolio_dir=repo,
                digest_path=digest,
                as_of_date="2026-12-22",
                deliver_pr_fn=deliver_mock,
            )
            self.assertEqual(res, {"outcome": "no_diff", "pr_url": "", "branch": "portfolio-sync/2026-12-22"})
            deliver_mock.assert_not_called()
            self.assertEqual(len(self._list_worktrees(repo)), 1)

    def test_tier_a_disallowed_file_rejected_before_deliver_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            _origin, repo, digest = self._init_portfolio_repo(
                base,
                apply_script=(
                    "from pathlib import Path\n"
                    "Path('src/data/telemetry.generated.json').write_text('{\"commits\": 20}\\n', encoding='utf-8')\n"
                    "Path('src/data/narrative.ts').write_text('export const x = 1;\\n', encoding='utf-8')\n"
                ),
                validate_script="pass\n",
            )
            deliver_mock = mock.Mock()
            with self.assertRaisesRegex(RuntimeError, "disallowed paths"):
                _execute_tier_a_metrics_pr(
                    portfolio_dir=repo,
                    digest_path=digest,
                    as_of_date="2026-12-22",
                    deliver_pr_fn=deliver_mock,
                )
            deliver_mock.assert_not_called()
            self.assertEqual(len(self._list_worktrees(repo)), 1)

    def test_tier_a_validation_failure_aborts_before_deliver_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            _origin, repo, digest = self._init_portfolio_repo(
                base,
                apply_script=(
                    "from pathlib import Path\n"
                    "Path('src/data/telemetry.generated.json').write_text('{\"commits\": 20}\\n', encoding='utf-8')\n"
                ),
                validate_script="import sys\nsys.stderr.write('cv mismatch\\n')\nsys.exit(1)\n",
            )
            deliver_mock = mock.Mock()
            with self.assertRaisesRegex(RuntimeError, "cv mismatch"):
                _execute_tier_a_metrics_pr(
                    portfolio_dir=repo,
                    digest_path=digest,
                    as_of_date="2026-12-22",
                    deliver_pr_fn=deliver_mock,
                )
            deliver_mock.assert_not_called()
            self.assertEqual(len(self._list_worktrees(repo)), 1)


class TestPortfolioDeployTargetAndTimer(unittest.TestCase):
    def test_brain_prompt_wall5_rubric(self) -> None:
        text = (FACTORY_CFG / "prompts" / "brain.md").read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLess(len(lines), 80)
        for token in (
            "Wall 5",
            "portfolio-sync/*",
            "@butakov.su",
            "mailto:",
            ".svc.cluster.local",
            "internal hostnames",
            "Swiss datasheet",
            "src/data/telemetry.generated.json",
            "src/data/*.ts",
            "CV.md",
            "SKILLS_EVIDENCE_MATRIX.md",
            "merge_mode: review_pr",
            "never auto-merge",
        ):
            self.assertIn(token, text)
        wall5_lines = [line for line in lines if "Wall 5" in line]
        self.assertEqual(len(wall5_lines), 1)
        self.assertNotRegex(wall5_lines[0], r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
        self.assertNotIn("ts.net", wall5_lines[0])
    def test_deploy_targets_contains_portfolio(self) -> None:
        _kube_repo, targets, _auto_entries = load_deploy_targets_config(
            config_path=FACTORY_CFG / "deploy-targets.json"
        )
        self.assertIn("portfolio", targets)
        target = targets["portfolio"]
        self.assertEqual(target["tag_strategy"], "release_tag")
        self.assertEqual(target["stages"][0]["overlay"], "portfolio/overlays/prod")
        self.assertEqual(target["stages"][0]["cluster"], "bay")
        self.assertEqual(target["stages"][0]["kustomization"], "portfolio")

    def test_systemd_portfolio_sync_timer_master_only(self) -> None:
        timer_text = (SYSTEMD_USER_DIR / "factory-portfolio-sync.timer").read_text(encoding="utf-8")
        svc_text = (SYSTEMD_USER_DIR / "factory-portfolio-sync.service").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 23:30:00", timer_text)
        self.assertIn("portfolio-sync tick --if-master --json", svc_text)

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            unit_dir = home / ".config" / "systemd" / "user"
            unit_dir.mkdir(parents=True)
            (unit_dir / "factory-watch.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-portfolio-sync.timer").write_text(timer_text, encoding="utf-8")
            cfg_dir = home / ".config" / "factory"
            cfg_dir.mkdir(parents=True)

            def fake_subproc(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="disabled\n", stderr="")
                if cmd[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(cmd, 3, stdout="inactive\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "master"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/systemctl"):
                with mock.patch("lib.fleet.subprocess.run", side_effect=fake_subproc):
                    master_res = fleet._ensure_factory_systemd_units(home)
            self.assertIn("factory-portfolio-sync.timer", master_res["services"])

            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "worker"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/systemctl"):
                with mock.patch("lib.fleet.subprocess.run", side_effect=fake_subproc):
                    worker_res = fleet._ensure_factory_systemd_units(home)
            self.assertNotIn("factory-portfolio-sync.timer", worker_res["services"])


if __name__ == "__main__":
    unittest.main()
