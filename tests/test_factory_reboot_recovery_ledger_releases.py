"""Tests for Reboot Recovery Slice A: runtime_meta, locks, deploy_boot_id migration, and PID-recycling guard."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = ROOT / "factory/.config/factory"
if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.ledger import FactoryLedger  # noqa: E402
from lib.releases import ReleaseWatcher, _pid_alive, read_boot_id  # noqa: E402


class RebootRecoveryLedgerReleasesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "state.db"
        self.ledger = FactoryLedger(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_runtime_meta_get_set_overwrite(self) -> None:
        self.assertIsNone(self.ledger.get_runtime_meta("last_boot_id"))
        self.ledger.set_runtime_meta("last_boot_id", "boot-aaa", now=100.0)
        self.assertEqual(self.ledger.get_runtime_meta("last_boot_id"), "boot-aaa")

        self.ledger.set_runtime_meta("last_boot_id", "boot-bbb", now=200.0)
        self.assertEqual(self.ledger.get_runtime_meta("last_boot_id"), "boot-bbb")

        with self.ledger._connect() as conn:
            row = conn.execute(
                "SELECT value, updated_at FROM runtime_meta WHERE key = ?",
                ("last_boot_id",),
            ).fetchone()
        self.assertEqual(str(row["value"]), "boot-bbb")
        self.assertAlmostEqual(float(row["updated_at"]), 200.0)

    def test_list_locks_and_delete_lock(self) -> None:
        self.assertEqual(self.ledger.list_locks(), [])
        ok1, _ = self.ledger.acquire_lock("wiki", "lane-1")
        ok2, _ = self.ledger.acquire_lock("hq_rotate:boot-old", "rotator")
        self.assertTrue(ok1)
        self.assertTrue(ok2)

        locks = self.ledger.list_locks()
        self.assertEqual([item["name"] for item in locks], ["hq_rotate:boot-old", "wiki"])
        self.assertEqual(locks[0]["holder"], "rotator")
        self.assertIsInstance(locks[0]["acquired_at"], float)

        self.assertTrue(self.ledger.delete_lock("hq_rotate:boot-old"))
        self.assertFalse(self.ledger.delete_lock("hq_rotate:boot-old"))
        self.assertEqual([item["name"] for item in self.ledger.list_locks()], ["wiki"])

    def test_releases_deploy_boot_id_migration_from_legacy_db(self) -> None:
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
                deploy_pid, created_at, updated_at
            ) VALUES ('rel-legacy', '/tmp/app', 'app', 'deadbeef', 'deploying', 12345, 1.0, 1.0)
            """
        )
        conn.commit()
        conn.close()

        migrated = FactoryLedger(legacy_db)
        rel = migrated.get_release("rel-legacy")
        self.assertIsNotNone(rel)
        assert rel is not None
        self.assertIsNone(rel.deploy_boot_id)
        self.assertIn("deploy_boot_id", rel.to_dict())
        self.assertIsNone(rel.to_dict()["deploy_boot_id"])

        updated = migrated.update_release("rel-legacy", deploy_boot_id="boot-123")
        self.assertEqual(updated.deploy_boot_id, "boot-123")

    def test_pid_alive_boot_id_guard(self) -> None:
        my_pid = os.getpid()
        self.assertTrue(_pid_alive(my_pid))
        self.assertTrue(_pid_alive(my_pid, boot_id=None))
        self.assertTrue(_pid_alive(my_pid, boot_id=""))
        self.assertTrue(_pid_alive(my_pid, boot_id="boot-same", current_boot_id="boot-same"))

        with mock.patch("lib.releases.os.kill") as mock_kill:
            self.assertFalse(_pid_alive(my_pid, boot_id="boot-old", current_boot_id="boot-new"))
            mock_kill.assert_not_called()

        self.assertFalse(_pid_alive(None))
        self.assertFalse(_pid_alive(0))
        self.assertFalse(_pid_alive(-1))

    def test_tick_deploying_stale_boot_empty_log_fails_without_kill(self) -> None:
        log_path = self.tmp_dir / "deploy-empty.log"
        log_path.write_text("", encoding="utf-8")
        self.ledger.create_release(
            release_id="rel-reboot-empty",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="1111222233334444",
            status="deploying",
            tag="v1.0.0",
            stages=[{"name": "prod", "overlay": "apps/app", "images": ["app"]}],
        )
        rel = self.ledger.update_release(
            "rel-reboot-empty",
            deploy_pid=os.getpid(),
            deploy_boot_id="boot-old",
            deploy_log_path=str(log_path),
        )
        watcher = ReleaseWatcher(
            self.ledger,
            kube_repo_override=self.tmp_dir / "kube-missing",
        )
        with (
            mock.patch("lib.releases.read_boot_id", return_value="boot-new"),
            mock.patch("lib.releases.os.kill") as mock_kill,
        ):
            updated = watcher._tick_deploying(rel)
            mock_kill.assert_not_called()

        self.assertEqual(updated.status, "deploy_failed")
        self.assertIsNone(updated.deploy_pid)
        self.assertIsNone(updated.deploy_boot_id)
        self.assertIn("reboot", (updated.error_summary or "").lower())
        self.assertIn("stale pid", (updated.error_summary or "").lower())

    def test_tick_deploying_stale_boot_partial_log_fails_without_kill(self) -> None:
        log_path = self.tmp_dir / "deploy-partial.log"
        log_path.write_text("Running kustomize edit...\nOpening PR...\n", encoding="utf-8")
        self.ledger.create_release(
            release_id="rel-reboot-partial",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="1111222233335555",
            status="deploying",
            tag="v1.0.1",
            stages=[{"name": "prod", "overlay": "apps/app", "images": ["app"]}],
        )
        rel = self.ledger.update_release(
            "rel-reboot-partial",
            deploy_pid=os.getpid(),
            deploy_boot_id="boot-old",
            deploy_log_path=str(log_path),
        )
        watcher = ReleaseWatcher(
            self.ledger,
            kube_repo_override=self.tmp_dir / "kube-missing",
        )
        with (
            mock.patch("lib.releases.read_boot_id", return_value="boot-new"),
            mock.patch("lib.releases.os.kill") as mock_kill,
        ):
            updated = watcher._tick_deploying(rel)
            mock_kill.assert_not_called()

        self.assertEqual(updated.status, "deploy_failed")
        self.assertIsNone(updated.deploy_pid)
        self.assertIsNone(updated.deploy_boot_id)
        self.assertIn("reboot", (updated.error_summary or "").lower())
        self.assertIn("stale pid", (updated.error_summary or "").lower())

    def test_tick_deploying_stale_boot_completed_merge_log_recovers(self) -> None:
        merge_sha = "abcdef0123456789abcdef0123456789abcdef01"
        log_path = self.tmp_dir / "deploy-merged.log"
        log_path.write_text(
            f"PR #42: https://git.example.com/org/kube-lvl47/pulls/42\n"
            f"merged as {merge_sha} on master\n",
            encoding="utf-8",
        )
        self.ledger.create_release(
            release_id="rel-reboot-merged",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="1111222233336666",
            status="deploying",
            tag="v1.0.2",
            stages=[{"name": "prod", "overlay": "apps/app", "images": ["app"]}],
        )
        rel = self.ledger.update_release(
            "rel-reboot-merged",
            deploy_pid=os.getpid(),
            deploy_boot_id="boot-old",
            deploy_log_path=str(log_path),
        )
        watcher = ReleaseWatcher(
            self.ledger,
            kube_repo_override=self.tmp_dir / "kube-missing",
        )
        with (
            mock.patch("lib.releases.read_boot_id", return_value="boot-new"),
            mock.patch("lib.releases.os.kill") as mock_kill,
        ):
            updated = watcher._tick_deploying(rel)
            mock_kill.assert_not_called()

        self.assertEqual(updated.status, "verifying_rollout")
        self.assertIsNone(updated.deploy_pid)
        self.assertIsNone(updated.deploy_boot_id)
        self.assertEqual(updated.kube_pr_number, 42)
        self.assertEqual(updated.kube_merge_sha, merge_sha)

    def test_has_other_running_deploy_ignores_stale_boot_pid(self) -> None:
        self.ledger.create_release(
            release_id="rel-other",
            repo_root="/tmp/app",
            repo_name="app",
            commit_sha="aaaa1111bbbb2222",
            status="deploying",
        )
        self.ledger.update_release(
            "rel-other",
            deploy_pid=os.getpid(),
            deploy_boot_id="boot-old",
        )
        watcher = ReleaseWatcher(self.ledger)
        with mock.patch("lib.releases.read_boot_id", return_value="boot-new"):
            self.assertFalse(watcher._has_other_running_deploy("rel-cur"))
        with mock.patch("lib.releases.read_boot_id", return_value="boot-old"):
            self.assertTrue(watcher._has_other_running_deploy("rel-cur"))

    def test_read_boot_id_non_empty(self) -> None:
        boot_id = read_boot_id()
        self.assertIsInstance(boot_id, str)
        self.assertTrue(boot_id)


if __name__ == "__main__":
    unittest.main()
