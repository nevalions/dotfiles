"""Tests for Factory Audit Slice 4 (B5a admission, B5b fleet reload warning, B6 review_verdicts snapshot)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

FACTORY_DIR = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.fleet import (  # noqa: E402
    RemoteHostSnapshot,
    build_local_snapshot,
    deserialize_remote_snapshot,
    format_fleet_sync_dotfiles_text,
    sync_local_dotfiles,
)
from lib.ledger import FactoryLedger  # noqa: E402
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    check_deferred_until,
    check_manual_or_wrong_repo,
    detect_manual_or_wrong_repo_markers,
    run_pre_spawn_admission_preflight,
)


def _cand(
    issue_id: str = "dot-1",
    *,
    repo: str = "dotfiles",
    repo_path: str = "/tmp/dotfiles",
    title: str = "Fix statusline rendering",
    description: str = "Normal actionable bugfix.",
    notes: str = "",
    labels: tuple[str, ...] = (),
) -> ProactiveCandidate:
    return ProactiveCandidate(
        issue_id=issue_id,
        repo=repo,
        repo_path=repo_path,
        title=title,
        priority=2,
        status="open",
        description=description,
        notes=notes,
        labels=labels,
    )


class TestB5aDeferredUntilAndTerminalHandoff(unittest.TestCase):
    def test_deferred_until_future_date_defers_and_bounds_snooze(self) -> None:
        now_ts = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()

        far = _cand(notes="Please defer until 2099-01-01 after vendor cutover.")
        res_far = check_deferred_until(far, now=now_ts)
        self.assertFalse(res_far.admitted)
        self.assertEqual(res_far.category, "deferred_until")
        self.assertEqual(res_far.reasons, ("deferred_until:2099-01-01",))
        self.assertEqual(res_far.snooze_seconds, 14.0 * 86400.0)

        near = _cand(description="Wait until 2026-12-31 before running migration.")
        res_near = check_deferred_until(near, now=now_ts)
        self.assertFalse(res_near.admitted)
        self.assertEqual(res_near.category, "deferred_until")
        self.assertGreaterEqual(res_near.snooze_seconds, 3600.0)
        self.assertLessEqual(res_near.snooze_seconds, 14.0 * 86400.0)

        not_before = _cand(title="Not before 2099-05-01: rotate cert")
        res_nb = check_deferred_until(not_before, now=now_ts)
        self.assertFalse(res_nb.admitted)
        self.assertEqual(res_nb.category, "deferred_until")

        snoozed = _cand(notes="Snoozed until 2099-03-15")
        res_sn = check_deferred_until(snoozed, now=now_ts)
        self.assertFalse(res_sn.admitted)
        self.assertEqual(res_sn.category, "deferred_until")

    def test_deferred_until_allows_past_today_and_malformed_dates(self) -> None:
        now_ts = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()

        for text in (
            "defer until 2020-01-01",
            "wait until 2026-12-30",
            "snooze until 2099-02-30",
            "not before 2026-13-45",
        ):
            with self.subTest(text=text):
                res = check_deferred_until(_cand(notes=text), now=now_ts)
                self.assertTrue(res.admitted)

    def test_terminal_handoff_markers_in_notes_only(self) -> None:
        moved_other = _cand(repo="kube-lvl47", notes="Moved to dotfiles for follow-up.")
        res_moved = check_manual_or_wrong_repo(moved_other)
        self.assertFalse(res_moved.admitted)
        self.assertEqual(res_moved.category, "manual_or_wrong_repo")
        self.assertIn("wrong_repo", res_moved.manual_markers)

        moved_same = _cand(repo="dotfiles", notes="Moved to dotfiles from draft backlog.")
        self.assertEqual(detect_manual_or_wrong_repo_markers(moved_same), ())

        moved_prose = _cand(
            repo="dotfiles",
            description="Logic moved to helper-mod in previous refactor; update tests.",
        )
        self.assertEqual(detect_manual_or_wrong_repo_markers(moved_prose), ())

        superseded = _cand(notes="Superseded by PR #42.")
        self.assertIn("superseded", detect_manual_or_wrong_repo_markers(superseded))

        delivered = _cand(notes="Already delivered on origin/main in abc1234.")
        self.assertIn("already_delivered", detect_manual_or_wrong_repo_markers(delivered))

        op_only = _cand(notes="Operator-only post-merge DNS check.")
        self.assertIn("manual_only", detect_manual_or_wrong_repo_markers(op_only))

        normal = _cand(
            title="Fix retry backoff in worker",
            description="Add exponential backoff when HTTP 503 is returned.",
            notes="Verified locally; moved to production soon after tests pass.",
        )
        self.assertTrue(check_manual_or_wrong_repo(normal).admitted)

    def test_preflight_runs_deferred_until_and_terminal_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "dotfiles"
            (repo / ".beads").mkdir(parents=True)
            now_ts = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()

            c_defer = _cand(repo_path=str(repo), notes="defer until 2099-01-01")
            res_defer = run_pre_spawn_admission_preflight(
                c_defer,
                now=now_ts,
                require_beads=True,
                check_bead_freshness=False,
            )
            self.assertFalse(res_defer.admitted)
            self.assertEqual(res_defer.category, "deferred_until")

            c_ok = _cand(repo_path=str(repo), notes="Ready to implement.")
            res_ok = run_pre_spawn_admission_preflight(
                c_ok,
                now=now_ts,
                require_beads=True,
                check_bead_freshness=False,
            )
            self.assertTrue(res_ok.admitted)

            c_enriched = _cand(repo_path=str(repo))
            res_enriched = run_pre_spawn_admission_preflight(
                c_enriched,
                now=now_ts,
                require_beads=True,
                check_bead_freshness=True,
                bead_detail_fn=lambda _c: {
                    "bead": {"status": "open", "notes": "Already delivered on origin/main."}
                },
            )
            self.assertFalse(res_enriched.admitted)
            self.assertEqual(res_enriched.category, "manual_or_wrong_repo")
            self.assertIn("already_delivered", res_enriched.manual_markers)


class TestB5bFleetSyncReloadWarning(unittest.TestCase):
    def _init_repo_with_origin(self, root: Path, rel_file: str) -> tuple[Path, Path]:
        origin = root / "origin.git"
        repo = root / "dotfiles"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "main"], check=True, capture_output=True)
        (repo / "README.md").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)

        pusher = root / "pusher"
        subprocess.run(["git", "clone", str(origin), str(pusher)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(pusher), "config", "user.name", "Test"], check=True)
        target = pusher / rel_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(pusher), "add", rel_file], check=True)
        subprocess.run(["git", "-C", str(pusher), "commit", "-m", "update"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "push", "origin", "main"], check=True, capture_output=True)
        return repo, root / "home"

    def test_warns_when_factory_code_changes_and_daemon_already_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, home = self._init_repo_with_origin(root, "factory/.config/factory/lib/proactive.py")
            home.mkdir()
            with mock.patch(
                "lib.fleet._ensure_factory_systemd_units",
                return_value={
                    "services": {
                        "factory-watch.service": "already_active",
                        "factory-api.service": "already_active",
                    },
                    "linger": True,
                    "warnings": [],
                },
            ), mock.patch("lib.fleet._detect_dotfiles_packages", return_value=[]):
                res = sync_local_dotfiles(repo_dir=repo, target_home=home, pull=True)

            self.assertTrue(res["ok"])
            self.assertTrue(res["pulled"])
            self.assertEqual(
                res["services_need_restart"],
                ["factory-watch.service", "factory-api.service"],
            )
            self.assertEqual(len(res["warnings"]), 1)
            self.assertIn("remained already_active; restart to load new code", res["warnings"][0])
            text = format_fleet_sync_dotfiles_text(
                {
                    "dry_run": False,
                    "host": "bay-claw",
                    "role": "master",
                    "hosts": {"bay-claw": res},
                    "offline_machines": [],
                    "summary": {"ok": True, "applied_packages": 0, "would_apply_packages": 0, "failed_hosts": 0},
                }
            )
            self.assertIn("warnings=[factory code updated", text)

    def test_no_warning_when_only_non_factory_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, home = self._init_repo_with_origin(root, "README.md")
            home.mkdir()
            with mock.patch(
                "lib.fleet._ensure_factory_systemd_units",
                return_value={
                    "services": {"factory-watch.service": "already_active"},
                    "linger": True,
                    "warnings": [],
                },
            ), mock.patch("lib.fleet._detect_dotfiles_packages", return_value=[]):
                res = sync_local_dotfiles(repo_dir=repo, target_home=home, pull=True)

            self.assertTrue(res["ok"])
            self.assertTrue(res["pulled"])
            self.assertEqual(res["services_need_restart"], [])
            self.assertEqual(res["warnings"], [])


class TestB6RemoteSnapshotReviewVerdicts(unittest.TestCase):
    def test_review_verdicts_round_trip_and_default_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(Path(tmp) / "factory.db")
            ledger.record_event(
                lane_id="dot-1",
                kind="review_verdict",
                payload={"verdict": "approve", "cap_exceeded": False, "extra": "ignored"},
            )
            ledger.record_event(
                lane_id="dot-2",
                kind="review_verdict",
                payload={"verdict": "request_changes", "cap_exceeded": True},
            )
            ledger.record_event(
                lane_id="dot-3",
                kind="other_event",
                payload={"verdict": "approve"},
            )

            raw = build_local_snapshot(ledger, include_beads=False, include_skills=False)
            self.assertEqual(len(raw["review_verdicts"]), 2)
            self.assertEqual(raw["review_verdicts"][0]["lane_id"], "dot-1")
            self.assertEqual(raw["review_verdicts"][0]["verdict"], "approve")
            self.assertFalse(raw["review_verdicts"][0]["cap_exceeded"])
            self.assertEqual(raw["review_verdicts"][1]["lane_id"], "dot-2")
            self.assertEqual(raw["review_verdicts"][1]["verdict"], "request_changes")
            self.assertTrue(raw["review_verdicts"][1]["cap_exceeded"])

            snap = deserialize_remote_snapshot("archlinux", raw)
            self.assertEqual(len(snap.review_verdicts), 2)
            self.assertEqual(snap.review_verdicts[1]["verdict"], "request_changes")
            self.assertTrue(snap.review_verdicts[1]["cap_exceeded"])

            legacy_raw = dict(raw)
            legacy_raw.pop("review_verdicts", None)
            legacy_snap = deserialize_remote_snapshot("old-worker", legacy_raw)
            self.assertEqual(legacy_snap.review_verdicts, [])
            self.assertEqual(RemoteHostSnapshot(machine="m", state="connected", ok=True).review_verdicts, [])


if __name__ == "__main__":
    unittest.main()
