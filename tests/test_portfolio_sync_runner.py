"""Offline unit tests for Gate 15 portfolio_materiality, portfolio_sync_runner, deploy-targets, and timer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parent.parent
FACTORY_CFG = DOTFILES_ROOT / "factory" / ".config" / "factory"
SYSTEMD_USER_DIR = DOTFILES_ROOT / "factory" / ".config" / "systemd" / "user"

if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib import fleet  # noqa: E402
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
    run_portfolio_sync,
    verify_private_manifest,
)
from lib.releases import load_deploy_targets_config  # noqa: E402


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

            def fake_create(repo_root: Path, title: str, **kwargs: Any) -> SimpleNamespace:
                created_calls.append({"repo_root": repo_root, "title": title, **kwargs})
                return SimpleNamespace(issue_id="portfolio-999")

            res1 = run_portfolio_sync(
                ledger=ledger,
                jev_router=router,
                manifest_path=manifest,
                portfolio_dir=tmp / "portfolio",
                wiki_dir=tmp / "wiki",
                state_dir=tmp / "state",
                run_cmd=fake_run,
                create_bead_fn=fake_create,
                find_open_bead_fn=lambda _: None,
            )
            self.assertEqual(res1["status"], "ok")
            self.assertEqual(res1["run"]["outcome"], "narrative_bead_created")
            self.assertEqual(res1["run"]["bead_id"], "portfolio-999")
            self.assertEqual(len(created_calls), 1)
            self.assertIn(AUTO_FACTORY_LABEL, created_calls[0]["labels"])
            self.assertIn(PORTFOLIO_SYNC_LABEL, created_calls[0]["labels"])
            self.assertIn("merge_mode: review_pr", created_calls[0]["description"])

            latest_digest = tmp / "state" / "latest-digest.json"
            self.assertTrue(latest_digest.is_file())
            self.assertEqual(os.stat(latest_digest).st_mode & 0o777, 0o600)

            res2 = run_portfolio_sync(
                ledger=ledger,
                jev_router=router,
                manifest_path=manifest,
                portfolio_dir=tmp / "portfolio",
                wiki_dir=tmp / "wiki",
                state_dir=tmp / "state",
                run_cmd=fake_run,
                create_bead_fn=fake_create,
                find_open_bead_fn=lambda _: "portfolio-999",
            )
            self.assertEqual(res2["run"]["outcome"], "narrative_bead_deduped")
            self.assertEqual(res2["run"]["bead_id"], "portfolio-999")
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(len(ledger.list_portfolio_sync_runs(limit=10)), 2)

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


class TestPortfolioDeployTargetAndTimer(unittest.TestCase):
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
