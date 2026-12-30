"""Tests for per-stage verifying_rollout_started_at rollout timeout accounting."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = ROOT / "factory/.config/factory"
if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.ledger import FactoryLedger  # noqa: E402
from lib.releases import HerdrClient, ReleaseWatcher, ResolvedDeployTarget, RolloutCheckResult  # noqa: E402


class _FakeForgejoClient:
    def __init__(self, *, closed_prs: list[dict] | None = None, open_prs: list[dict] | None = None) -> None:
        self._closed_prs = closed_prs or []
        self._open_prs = open_prs or []

    def list_pulls(self, slug: str, *, state: str = "open", limit: int = 30) -> list[dict]:
        if state == "closed":
            return list(self._closed_prs)
        return list(self._open_prs)


class ReleaseRolloutTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        self.kube_repo = self.tmp_dir / "kube-lvl47"
        self.kube_repo.mkdir(parents=True, exist_ok=True)
        self.ledger = FactoryLedger(self.db_path)
        self.watcher = ReleaseWatcher(
            self.ledger,
            herdr=HerdrClient(dry_run=True),
            kube_repo_override=self.kube_repo,
            rollout_timeout=900.0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_release_timestamps(
        self,
        release_id: str,
        *,
        created_at: float | None = None,
        updated_at: float | None = None,
        verifying_rollout_started_at: float | None = None,
        set_started_at: bool = False,
    ) -> None:
        sets: list[str] = []
        vals: list[float | None] = []
        if created_at is not None:
            sets.append("created_at = ?")
            vals.append(created_at)
        if updated_at is not None:
            sets.append("updated_at = ?")
            vals.append(updated_at)
        if set_started_at:
            sets.append("verifying_rollout_started_at = ?")
            vals.append(verifying_rollout_started_at)
        vals.append(release_id)
        with self.ledger._connect() as conn:
            conn.execute(f"UPDATE releases SET {', '.join(sets)} WHERE release_id = ?", vals)

    def _insert_event(
        self,
        kind: str,
        payload: dict,
        *,
        created_at: float,
        lane_id: str | None = None,
    ) -> None:
        self.ledger.record_event(kind, payload, lane_id=lane_id)
        with self.ledger._connect() as conn:
            row = conn.execute("SELECT MAX(id) AS max_id FROM events").fetchone()
            conn.execute("UPDATE events SET created_at = ? WHERE id = ?", (created_at, row["max_id"]))

    def _fake_target(self, stages: list[dict]) -> ResolvedDeployTarget:
        return ResolvedDeployTarget(
            repo_name="app",
            kube_repo=self.kube_repo,
            tag_strategy="release_tag",
            stages=stages,
            deploy_mode="auto_watch",
        )

    def test_legacy_db_migrates_verifying_rollout_started_at(self) -> None:
        legacy_db = self.tmp_dir / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.execute(
            """
            CREATE TABLE releases (
                release_id TEXT PRIMARY KEY,
                lane_id TEXT,
                issue_id TEXT,
                repo_root TEXT NOT NULL,
                repo_name TEXT NOT NULL,
                repo_slug TEXT,
                base_branch TEXT NOT NULL DEFAULT 'main',
                commit_sha TEXT NOT NULL,
                pr_number INTEGER,
                pr_url TEXT,
                tag TEXT,
                status TEXT NOT NULL,
                ci_state TEXT NOT NULL DEFAULT 'pending',
                ci_checks_json TEXT NOT NULL DEFAULT '{}',
                failed_checks_json TEXT NOT NULL DEFAULT '[]',
                risk_flags_json TEXT NOT NULL DEFAULT '[]',
                stages_json TEXT NOT NULL DEFAULT '[]',
                current_stage_idx INTEGER NOT NULL DEFAULT 0,
                deploy_mode TEXT NOT NULL DEFAULT 'none',
                deploy_pid INTEGER,
                deploy_log_path TEXT,
                kube_pr_number INTEGER,
                kube_pr_url TEXT,
                kube_merge_sha TEXT,
                previous_pins_json TEXT NOT NULL DEFAULT '{}',
                rollback_cmd TEXT,
                rollout_detail TEXT,
                last_notified_key TEXT,
                error_summary TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO releases (
                release_id, repo_root, repo_name, commit_sha, status,
                created_at, updated_at
            ) VALUES ('rel-legacy', '/tmp/app', 'app', 'deadbeef', 'verifying_rollout', 100.0, 100.0)
            """
        )
        conn.commit()
        conn.close()

        migrated = FactoryLedger(legacy_db)
        rel = migrated.get_release("rel-legacy")
        self.assertIsNotNone(rel)
        assert rel is not None
        self.assertIsNone(rel.verifying_rollout_started_at)
        self.assertIn("verifying_rollout_started_at", rel.to_dict())
        self.assertIsNone(rel.to_dict()["verifying_rollout_started_at"])

        updated = migrated.update_release("rel-legacy", verifying_rollout_started_at=1234.5)
        self.assertAlmostEqual(updated.verifying_rollout_started_at or 0.0, 1234.5)
        reloaded = migrated.get_release("rel-legacy")
        assert reloaded is not None
        self.assertAlmostEqual(reloaded.verifying_rollout_started_at or 0.0, 1234.5)

    def test_watching_autodeploy_merged_pr_starts_fresh_rollout_clock_and_times_out_after_15m(self) -> None:
        now = time.time()
        stage = {"name": "bay", "overlay": "apps/app/bay", "images": ["registry.example/app"], "auto_deploy": True}
        rel = self.ledger.create_release(
            release_id="rel-ad-merge",
            lane_id="lane-1",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="11111111",
            tag="v1.2.3",
            status="watching_autodeploy",
            deploy_mode="auto_watch",
            stages=[stage],
        )
        self._set_release_timestamps(rel.release_id, created_at=now - 1200.0, updated_at=now - 840.0)
        self._insert_event(
            "release_stage_entered",
            {"release_id": rel.release_id, "stage_idx": 0, "stage": "bay"},
            created_at=now - 840.0,
            lane_id="lane-1",
        )
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        client = _FakeForgejoClient(
            closed_prs=[
                {
                    "number": 42,
                    "html_url": "https://git.example/kube/pulls/42",
                    "title": "auto-deploy: apps/app/bay app=v1.2.3",
                    "body": "auto-deploy: apps/app/bay registry.example/app=v1.2.3",
                    "merged": True,
                    "merge_commit_sha": "abcdef0123456789",
                }
            ]
        )
        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch.object(self.watcher, "_resolve_repo_api", return_value=("https://git.example", "org/kube")),
            mock.patch.object(self.watcher, "_get_client", return_value=client),
            mock.patch("lib.releases.read_overlay_pins", return_value={"registry.example/app": "v1.2.2"}),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Waiting for Flux revision"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_watching_autodeploy(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            events = self.ledger.list_events(lane_id="lane-1", kind="release_rollout_started")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload.get("release_id"), rel.release_id)
            self.assertEqual(events[0].payload.get("stage_idx"), 0)
            self.assertEqual(events[0].payload.get("kube_merge_sha"), "abcdef0123456789")

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

            self._set_release_timestamps(
                rel.release_id,
                verifying_rollout_started_at=time.time() - 905.0,
                set_started_at=True,
            )
            rel = self.ledger.get_release(rel.release_id)
            assert rel is not None
            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "rollout_failed")
            self.assertIn("Rollout timed out after 15m", rel.error_summary or "")

    def test_watching_autodeploy_already_pinned_starts_fresh_rollout_clock(self) -> None:
        now = time.time()
        stage = {"name": "bay", "overlay": "apps/app/bay", "images": ["registry.example/app"], "auto_deploy": True}
        rel = self.ledger.create_release(
            release_id="rel-ad-pinned",
            lane_id="lane-2",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="22222222",
            tag="v2.0.0",
            status="watching_autodeploy",
            deploy_mode="auto_watch",
            stages=[stage],
        )
        self._set_release_timestamps(rel.release_id, created_at=now - 1200.0, updated_at=now - 840.0)
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch.object(self.watcher, "_resolve_repo_api", return_value=("https://git.example", "org/kube")),
            mock.patch.object(self.watcher, "_get_client", return_value=_FakeForgejoClient()),
            mock.patch("lib.releases._read_overlay_kustomization", return_value=("images: []", "pinsha123456")),
            mock.patch("lib.releases._overlay_pins_match_tag", return_value=True),
            mock.patch("lib.releases.read_overlay_pins", return_value={"registry.example/app": "v2.0.0"}),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Reconciling"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_watching_autodeploy(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            events = self.ledger.list_events(lane_id="lane-2", kind="release_rollout_started")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload.get("stage_idx"), 0)
            self.assertEqual(events[0].payload.get("kube_merge_sha"), "pinsha123456")

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

    def test_tick_deploying_merge_starts_fresh_rollout_clock_ignoring_old_deploy_started(self) -> None:
        now = time.time()
        log_path = self.tmp_dir / "bump.log"
        exit_path = Path(str(log_path) + ".exit")
        log_path.write_text("merged\n", encoding="utf-8")
        exit_path.write_text("0\n", encoding="utf-8")
        stage = {"name": "prod", "overlay": "apps/app/prod", "images": ["registry.example/app"]}
        rel = self.ledger.create_release(
            release_id="rel-deploy-merge",
            lane_id="lane-3",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="33333333",
            tag="v3.0.0",
            status="deploying",
            stages=[stage],
        )
        self.ledger.update_release(rel.release_id, deploy_log_path=str(log_path))
        self._set_release_timestamps(rel.release_id, created_at=now - 1200.0, updated_at=now - 1200.0)
        self._insert_event(
            "release_deploy_started",
            {"release_id": rel.release_id, "stage_idx": 0},
            created_at=now - 1200.0,
            lane_id="lane-3",
        )
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch("lib.releases._parse_bump_log", return_value=(77, "https://git.example/pulls/77", "depmerge1234")),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Deploying pods"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_deploying(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            events = self.ledger.list_events(lane_id="lane-3", kind="release_rollout_started")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload.get("kube_merge_sha"), "depmerge1234")

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

    def test_tick_await_deploy_approval_already_pinned_starts_fresh_rollout_clock(self) -> None:
        now = time.time()
        stage = {"name": "prod", "overlay": "apps/app/prod", "images": ["registry.example/app"]}
        rel = self.ledger.create_release(
            release_id="rel-await-pin",
            lane_id="lane-4",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="44444444",
            tag="v4.0.0",
            status="await_deploy_approval",
            stages=[stage],
        )
        self._set_release_timestamps(rel.release_id, created_at=now - 1200.0, updated_at=now - 1200.0)
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch("lib.releases._read_overlay_kustomization", return_value=("images: []", "awaitpin1234")),
            mock.patch("lib.releases._overlay_pins_newer_than_tag", return_value=None),
            mock.patch("lib.releases._overlay_pins_match_tag", return_value=True),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Flux syncing"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_await_deploy_approval(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            events = self.ledger.list_events(lane_id="lane-4", kind="release_rollout_started")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload.get("kube_merge_sha"), "awaitpin1234")

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

    def test_tick_deploy_failed_auto_recovery_starts_fresh_rollout_clock(self) -> None:
        now = time.time()
        stage = {"name": "prod", "overlay": "apps/app/prod", "images": ["registry.example/app"]}
        rel = self.ledger.create_release(
            release_id="rel-recover",
            lane_id="lane-5",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="55555555",
            tag="v5.0.0",
            status="deploy_failed",
            stages=[stage],
        )
        self.ledger.update_release(rel.release_id, error_summary="transient error")
        self._set_release_timestamps(rel.release_id, created_at=now - 1200.0, updated_at=now - 60.0)
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch("lib.releases._read_overlay_kustomization", return_value=("images: []", "recpin123456")),
            mock.patch("lib.releases._overlay_pins_newer_than_tag", return_value=None),
            mock.patch("lib.releases._overlay_pins_match_tag", return_value=True),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Recovering rollout"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_deploy_failed(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNone(rel.error_summary)
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            events = self.ledger.list_events(lane_id="lane-5", kind="release_rollout_started")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload.get("kube_merge_sha"), "recpin123456")
            recovered_events = self.ledger.list_events(lane_id="lane-5", kind="release_deploy_recovered")
            self.assertEqual(len(recovered_events), 1)

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

    def test_multi_stage_transition_clears_and_resets_rollout_clock(self) -> None:
        now = time.time()
        stages = [
            {"name": "bay", "overlay": "apps/app/bay", "images": ["registry.example/app"], "auto_deploy": True},
            {"name": "vas", "overlay": "apps/app/vas", "images": ["registry.example/app"], "auto_deploy": True},
        ]
        rel = self.ledger.create_release(
            release_id="rel-multistage",
            lane_id="lane-6",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="66666666",
            tag="v6.0.0",
            status="verifying_rollout",
            deploy_mode="auto_watch",
            stages=stages,
        )
        self._set_release_timestamps(
            rel.release_id,
            created_at=now - 1800.0,
            verifying_rollout_started_at=now - 1200.0,
            set_started_at=True,
        )
        self._insert_event(
            "release_rollout_started",
            {"release_id": rel.release_id, "stage_idx": 0, "kube_merge_sha": "stage0sha"},
            created_at=now - 1200.0,
            lane_id="lane-6",
        )
        rel = self.ledger.get_release(rel.release_id)
        assert rel is not None

        rel = self.watcher._enter_stage(rel, 1)
        self.assertEqual(rel.current_stage_idx, 1)
        self.assertEqual(rel.status, "watching_autodeploy")
        self.assertIsNone(rel.verifying_rollout_started_at)

        client = _FakeForgejoClient(
            closed_prs=[
                {
                    "number": 99,
                    "html_url": "https://git.example/kube/pulls/99",
                    "title": "auto-deploy: apps/app/vas app=v6.0.0",
                    "body": "auto-deploy: apps/app/vas registry.example/app=v6.0.0",
                    "merged": True,
                    "merge_commit_sha": "stage1sha1234",
                }
            ]
        )
        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target(stages)),
            mock.patch.object(self.watcher, "_resolve_repo_api", return_value=("https://git.example", "org/kube")),
            mock.patch.object(self.watcher, "_get_client", return_value=client),
            mock.patch("lib.releases.read_overlay_pins", return_value={"registry.example/app": "v5.9.9"}),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Stage 1 rolling out"),
            ),
        ):
            before = time.time()
            rel = self.watcher._tick_watching_autodeploy(rel)
            after = time.time()
            self.assertEqual(rel.status, "verifying_rollout")
            self.assertIsNotNone(rel.verifying_rollout_started_at)
            assert rel.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel.verifying_rollout_started_at, before)
            self.assertLessEqual(rel.verifying_rollout_started_at, after)

            rel = self.watcher._tick_verifying_rollout(rel)
            self.assertEqual(rel.status, "verifying_rollout")

        rel = self.watcher._enter_stage(rel, 2)
        self.assertEqual(rel.status, "deployed")
        self.assertIsNone(rel.verifying_rollout_started_at)

    def test_recheck_release_resets_or_clears_verifying_rollout_started_at(self) -> None:
        now = time.time()
        stage = {"name": "prod", "overlay": "apps/app/prod", "images": ["registry.example/app"]}
        rel_rf = self.ledger.create_release(
            release_id="rel-recheck-rf",
            lane_id="lane-7",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="77777777",
            tag="v7.0.0",
            status="rollout_failed",
            stages=[stage],
        )
        self._set_release_timestamps(
            rel_rf.release_id,
            created_at=now - 1800.0,
            verifying_rollout_started_at=now - 1200.0,
            set_started_at=True,
        )
        before = time.time()
        updated_rf = self.watcher.recheck_release(rel_rf.release_id)
        after = time.time()
        self.assertEqual(updated_rf.status, "verifying_rollout")
        self.assertIsNotNone(updated_rf.verifying_rollout_started_at)
        assert updated_rf.verifying_rollout_started_at is not None
        self.assertGreaterEqual(updated_rf.verifying_rollout_started_at, before)
        self.assertLessEqual(updated_rf.verifying_rollout_started_at, after)
        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target([stage])),
            mock.patch(
                "lib.releases.verify_stage_rollout",
                return_value=RolloutCheckResult("pending", "Rechecking"),
            ),
        ):
            still_verifying = self.watcher._tick_verifying_rollout(updated_rf)
            self.assertEqual(still_verifying.status, "verifying_rollout")

        for rel_id, status, expected_next in (
            ("rel-recheck-ci", "ci_failed", "post_merge_ci"),
            ("rel-recheck-df", "deploy_failed", "await_deploy_approval"),
        ):
            self.ledger.create_release(
                release_id=rel_id,
                repo_root="/tmp/app",
                repo_name="app",
                commit_sha="88888888",
                tag="v8.0.0",
                status=status,
                stages=[stage],
            )
            self._set_release_timestamps(
                rel_id,
                verifying_rollout_started_at=now - 600.0,
                set_started_at=True,
            )
            cleared = self.watcher.recheck_release(rel_id)
            self.assertEqual(cleared.status, expected_next)
            self.assertIsNone(cleared.verifying_rollout_started_at)

    def test_legacy_inflight_backfill_behaviors(self) -> None:
        now = time.time()
        stages = [
            {"name": "bay", "overlay": "apps/app/bay", "images": ["registry.example/app"]},
            {"name": "vas", "overlay": "apps/app/vas", "images": ["registry.example/app"]},
        ]
        pending = RolloutCheckResult("pending", "Still reconciling")

        with (
            mock.patch("lib.releases.resolve_deploy_target", return_value=self._fake_target(stages)),
            mock.patch("lib.releases.verify_stage_rollout", return_value=pending),
        ):
            rel_prior = self.ledger.create_release(
                release_id="rel-legacy-prior",
                lane_id="lane-b1",
                repo_root="/tmp/app",
                repo_name="app",
                commit_sha="a1111111",
                tag="v9.0.0",
                status="verifying_rollout",
                stages=stages,
            )
            self.ledger.update_release(rel_prior.release_id, current_stage_idx=1)
            self._set_release_timestamps(rel_prior.release_id, created_at=now - 1800.0)
            self._insert_event(
                "release_rollout_started",
                {"release_id": rel_prior.release_id, "stage_idx": 0, "kube_merge_sha": "s0"},
                created_at=now - 1700.0,
                lane_id="lane-b1",
            )
            self._insert_event(
                "release_deploy_started",
                {"release_id": rel_prior.release_id, "stage_idx": 1},
                created_at=now - 1600.0,
                lane_id="lane-b1",
            )
            self._insert_event(
                "release_stage_entered",
                {"release_id": rel_prior.release_id, "stage_idx": 1, "stage": "vas"},
                created_at=now - 1200.0,
                lane_id="lane-b1",
            )
            rel_prior = self.ledger.get_release(rel_prior.release_id)
            assert rel_prior is not None
            self.assertIsNone(rel_prior.verifying_rollout_started_at)

            before = time.time()
            rel_prior = self.watcher._tick_verifying_rollout(rel_prior)
            after = time.time()
            self.assertEqual(rel_prior.status, "verifying_rollout")
            self.assertIsNotNone(rel_prior.verifying_rollout_started_at)
            assert rel_prior.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel_prior.verifying_rollout_started_at, before)
            self.assertLessEqual(rel_prior.verifying_rollout_started_at, after)

            self._set_release_timestamps(
                rel_prior.release_id,
                verifying_rollout_started_at=time.time() - 905.0,
                set_started_at=True,
            )
            rel_prior = self.ledger.get_release(rel_prior.release_id)
            assert rel_prior is not None
            rel_prior = self.watcher._tick_verifying_rollout(rel_prior)
            self.assertEqual(rel_prior.status, "rollout_failed")

            rel_old_cur = self.ledger.create_release(
                release_id="rel-legacy-old-cur",
                lane_id="lane-b2",
                repo_root="/tmp/app",
                repo_name="app",
                commit_sha="b2222222",
                tag="v9.1.0",
                status="verifying_rollout",
                stages=stages,
            )
            self.ledger.update_release(rel_old_cur.release_id, current_stage_idx=1)
            self._insert_event(
                "release_stage_entered",
                {"release_id": rel_old_cur.release_id, "stage_idx": 1, "stage": "vas"},
                created_at=now - 1300.0,
                lane_id="lane-b2",
            )
            self._insert_event(
                "release_rollout_started",
                {"release_id": rel_old_cur.release_id, "stage_idx": 1, "kube_merge_sha": "s1"},
                created_at=now - 1000.0,
                lane_id="lane-b2",
            )
            rel_old_cur = self.ledger.get_release(rel_old_cur.release_id)
            assert rel_old_cur is not None
            rel_old_cur = self.watcher._tick_verifying_rollout(rel_old_cur)
            self.assertEqual(rel_old_cur.status, "rollout_failed")
            self.assertAlmostEqual(rel_old_cur.verifying_rollout_started_at or 0.0, now - 1000.0, places=2)

            rel_recheck_ev = self.ledger.create_release(
                release_id="rel-legacy-recheck-ev",
                lane_id="lane-b3",
                repo_root="/tmp/app",
                repo_name="app",
                commit_sha="c3333333",
                tag="v9.2.0",
                status="verifying_rollout",
                stages=stages,
            )
            self.ledger.update_release(rel_recheck_ev.release_id, current_stage_idx=1)
            self._insert_event(
                "release_stage_entered",
                {"release_id": rel_recheck_ev.release_id, "stage_idx": 1, "stage": "vas"},
                created_at=now - 1200.0,
                lane_id="lane-b3",
            )
            self._insert_event(
                "release_recheck",
                {"release_id": rel_recheck_ev.release_id, "to_status": "verifying_rollout"},
                created_at=now - 300.0,
                lane_id="lane-b3",
            )
            rel_recheck_ev = self.ledger.get_release(rel_recheck_ev.release_id)
            assert rel_recheck_ev is not None
            rel_recheck_ev = self.watcher._tick_verifying_rollout(rel_recheck_ev)
            self.assertEqual(rel_recheck_ev.status, "verifying_rollout")
            self.assertAlmostEqual(rel_recheck_ev.verifying_rollout_started_at or 0.0, now - 300.0, places=2)

            rel_err = self.ledger.create_release(
                release_id="rel-legacy-err",
                lane_id="lane-b4",
                repo_root="/tmp/app",
                repo_name="app",
                commit_sha="d4444444",
                tag="v9.3.0",
                status="verifying_rollout",
                stages=stages,
            )
            self._set_release_timestamps(rel_err.release_id, created_at=now - 1800.0)
            rel_err = self.ledger.get_release(rel_err.release_id)
            assert rel_err is not None
            with mock.patch.object(self.ledger, "list_events", side_effect=RuntimeError("db read failure")):
                before = time.time()
                rel_err = self.watcher._tick_verifying_rollout(rel_err)
                after = time.time()
            self.assertEqual(rel_err.status, "verifying_rollout")
            self.assertIsNotNone(rel_err.verifying_rollout_started_at)
            assert rel_err.verifying_rollout_started_at is not None
            self.assertGreaterEqual(rel_err.verifying_rollout_started_at, before)
            self.assertLessEqual(rel_err.verifying_rollout_started_at, after)


if __name__ == "__main__":
    unittest.main()
