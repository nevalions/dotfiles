"""Tests for Factory Audit Slice 1: A1 (compute_model_breakdown in stats), A3 (retired Flash providers), B6 (extra_verdicts federation)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.kube_watch import KubeWatchConfig, save_kube_watch_config  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.llm_router import default_flash_providers  # noqa: E402
from lib.stats import compute_stats, render_stats  # noqa: E402


def _load_factory_ctl():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_audit_slice1", str(FACTORY_CTL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestFactoryStatsAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def test_a1_compute_stats_model_breakdown_uses_initial_builder_model(self) -> None:
        self.ledger.create_lane(
            lane_id="lane-upgraded",
            issue_id="demo-1",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(self.root / "wt-1"),
            branch="factory/demo-1",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="tier-top",
            pipeline_meta={"initial_builder_model": "tier-fast"},
        )
        self.ledger.update_lane("lane-upgraded", status="DONE", stage="done", first_pass_accept=0, repair_rounds=2, completed_at=200.0)

        report = compute_stats(self.ledger, include_jev=False)
        rows = {row["key"]: row for row in report["breakdowns"]["model"]}

        self.assertIn("tier-fast", rows)
        self.assertNotIn("tier-top", rows)
        self.assertEqual(rows["tier-fast"]["total_lanes"], 1)
        self.assertEqual(rows["tier-fast"]["completed_lanes"], 1)
        self.assertEqual(rows["tier-fast"]["upgraded_lanes"], 1)
        self.assertEqual(rows["tier-fast"]["upgraded_to"], {"tier-top": 1})
        self.assertEqual(rows["tier-fast"]["rescued_lanes"], 0)

        rendered = render_stats(report)
        self.assertIn("tier-fast", rendered)

    def test_a3_kube_watch_status_separates_retired_flash_providers(self) -> None:
        active_key = default_flash_providers()[0].provider_key
        retired_key = "kimi-coding/kimi-for-coding"
        self.ledger.record_provider_failure(active_key, "timeout", failure_threshold=1, cooldown_s=300.0, now=100.0)
        self.ledger.record_provider_failure(retired_key, "deprecated", failure_threshold=1, cooldown_s=300.0, now=100.0)

        cfg_path = self.root / "kube_watch.json"
        save_kube_watch_config(KubeWatchConfig(), config_path=cfg_path)

        mod = _load_factory_ctl()
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = mod.main(["--db", str(self.db_path), "kube-watch", "status", "--config", str(cfg_path)])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())

        active_keys = [p["provider_key"] for p in payload["flash_providers_health"]]
        retired_entries = {p["provider_key"]: p for p in payload["retired_providers"]}

        self.assertEqual(active_keys, [active_key])
        self.assertIn(retired_key, retired_entries)
        self.assertTrue(retired_entries[retired_key]["retired"])

    def test_a3_kube_watch_status_respects_custom_flash_providers_config(self) -> None:
        custom_key = "custom-prov/flash-x"
        retired_default_key = default_flash_providers()[0].provider_key
        self.ledger.record_provider_failure(custom_key, "err1", failure_threshold=1, cooldown_s=60.0, now=100.0)
        self.ledger.record_provider_failure(retired_default_key, "err2", failure_threshold=1, cooldown_s=60.0, now=100.0)

        cfg_path = self.root / "kube_watch_custom.json"
        save_kube_watch_config(
            KubeWatchConfig(
                flash_providers=(
                    {
                        "provider": "custom-prov",
                        "model": "flash-x",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "CUSTOM_API_KEY",
                    },
                )
            ),
            config_path=cfg_path,
        )

        mod = _load_factory_ctl()
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = mod.main(["--db", str(self.db_path), "kube-watch", "status", "--config", str(cfg_path)])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())

        self.assertEqual([p["provider_key"] for p in payload["flash_providers_health"]], [custom_key])
        self.assertEqual([p["provider_key"] for p in payload["retired_providers"]], [retired_default_key])
        self.assertTrue(payload["retired_providers"][0]["retired"])

    def test_b6_compute_stats_merges_and_dedupes_extra_verdicts(self) -> None:
        self.ledger.create_lane(
            lane_id="local-1",
            issue_id="local-1",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(self.root / "wt-local"),
            branch="factory/local-1",
            base_branch="main",
            base_sha="abc",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="tier-fast",
        )
        remote_lane = self.ledger.create_lane(
            lane_id="remote-1",
            issue_id="remote-1",
            repo_root=str(self.root / "demo"),
            repo_name="demo",
            worktree_path=str(self.root / "wt-remote"),
            branch="factory/remote-1",
            base_branch="main",
            base_sha="def",
            delivery_mode="deliver",
            delivery_style="direct_squash",
            lane_count=2,
            builder_model="tier-fast",
        )
        self.ledger.record_event(
            "review_verdict",
            {"event_id": "ev-shared", "verdict": "PASS", "cap_exceeded": False},
            lane_id="local-1",
        )

        extra_verdicts = [
            {"event_id": "ev-shared", "lane_id": "local-1", "verdict": "PASS", "cap_exceeded": False},
            {"event_id": "ev-rem-1", "lane_id": "remote-1", "verdict": "FIX", "cap_exceeded": True},
            {"event_id": "ev-rem-1", "lane_id": "remote-1", "verdict": "FIX", "cap_exceeded": True},
            {"event_id": "ev-other", "lane_id": "untracked-lane", "verdict": "PASS", "cap_exceeded": False},
            {"lane_id": "remote-1", "verdict": "PASS", "cap_exceeded": False},
        ]

        report = compute_stats(
            self.ledger,
            include_jev=False,
            extra_lanes=[remote_lane],
            extra_verdicts=extra_verdicts,
        )
        verdicts = report["verdicts"]
        self.assertEqual(verdicts["total"], 3)
        self.assertEqual(verdicts["by_verdict"], {"PASS": 2, "FIX": 1})
        self.assertEqual(verdicts["cap_exceeded_count"], 1)


if __name__ == "__main__":
    unittest.main()
