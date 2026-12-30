"""Offline unit tests for proactive in-flight digest boot tracking and reconciliation."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.ledger import FactoryLedger  # noqa: E402
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    ProactiveTickPlan,
    _read_boot_id,
    execute_proactive_plan,
    reconcile_interrupted_proactive_digests,
)


class TestProactiveDigestBootTracking(unittest.TestCase):
    def _make_ledger(self, tmp: str) -> FactoryLedger:
        return FactoryLedger(Path(tmp) / "state.db")

    def test_dispatch_records_proactive_digest_dispatched_with_boot_id_and_item_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._make_ledger(tmp)
            prop = ProactiveCandidate(
                issue_id="kube-4w2i9",
                title="Investigate reboot recovery",
                priority=1,
                status="open",
                repo="kube-lvl47",
                repo_path="/home/linroot/kube-lvl47",
            )
            rel_alert = {
                "dedupe_key": "rel:kube-lvl47:abc123",
                "triage_issue_id": "kube-rel1",
                "repo_name": "kube-lvl47",
                "status": "deploy_failed",
                "commit_sha": "abc123456789",
            }
            plan = ProactiveTickPlan(
                proposals=(prop,),
                release_alerts=(rel_alert,),
                execution_mode="master",
            )
            sent_messages: list[str] = []

            def _notify(msg: str) -> dict[str, object]:
                sent_messages.append(msg)
                return {"delivered": True, "target": "proactive"}

            with mock.patch("lib.proactive._read_boot_id", return_value="boot-aaa-111"):
                execute_proactive_plan(
                    plan,
                    ledger=ledger,
                    spawn_local_fn=lambda _i, _r: {},
                    notify_agent_fn=_notify,
                    dry_run=False,
                    now=1700000000.0,
                )

            self.assertEqual(len(sent_messages), 1)
            self.assertTrue(sent_messages[0].startswith("PROACTIVE_DIGEST "))
            digest_payload = json.loads(sent_messages[0][len("PROACTIVE_DIGEST ") :])
            digest_id = digest_payload["digest_id"]
            self.assertTrue(digest_id.startswith("digest-"))

            events = ledger.list_events(kind="proactive_digest_dispatched")
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.lane_id, "")
            self.assertEqual(ev.payload["digest_id"], digest_id)
            self.assertEqual(ev.payload["boot_id"], "boot-aaa-111")
            self.assertEqual(ev.payload["item_keys"], [prop.dedupe_key(), "rel:kube-lvl47:abc123"])
            self.assertEqual(ev.payload["count"], 2)
            self.assertEqual(ev.payload["dispatched_at"], 1700000000.0)

    def test_reconcile_dry_run_reports_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._make_ledger(tmp)
            ledger.record_event(
                kind="proactive_digest_dispatched",
                lane_id="",
                payload={
                    "digest_id": "digest-old1",
                    "boot_id": "boot-prev",
                    "item_keys": ["kube-lvl47:kube-4w2i9"],
                    "count": 1,
                    "dispatched_at": 100.0,
                },
            )
            res = reconcile_interrupted_proactive_digests(
                ledger,
                current_boot_id="boot-curr",
                dry_run=True,
                now=200.0,
            )
            self.assertEqual(res["current_boot_id"], "boot-curr")
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["aborted_count"], 1)
            self.assertEqual(res["interrupted_digests"][0]["digest_id"], "digest-old1")
            self.assertEqual(res["interrupted_digests"][0]["origin_boot_id"], "boot-prev")
            self.assertEqual(res["interrupted_digests"][0]["recovered_on_boot_id"], "boot-curr")
            self.assertEqual(res["interrupted_digests"][0]["item_keys"], ["kube-lvl47:kube-4w2i9"])
            self.assertEqual(res["interrupted_digests"][0]["aborted_at"], 200.0)
            self.assertEqual(ledger.list_events(kind="proactive_digest_aborted"), [])

    def test_reconcile_aborts_prior_boot_only_preserves_triage_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._make_ledger(tmp)
            ledger.upsert_proactive_triage(
                dedupe_key="kube-lvl47:done-1",
                issue_id="done-1",
                verdict="work",
                repo="kube-lvl47",
                reason="already triaged",
                now=90.0,
            )
            ledger.record_event(
                kind="proactive_digest_dispatched",
                lane_id="",
                payload={
                    "digest_id": "digest-interrupted",
                    "boot_id": "boot-prev",
                    "item_keys": ["kube-lvl47:kube-4w2i9"],
                    "count": 1,
                    "dispatched_at": 100.0,
                },
            )
            ledger.record_event(
                kind="proactive_digest_dispatched",
                lane_id="",
                payload={
                    "digest_id": "digest-completed",
                    "boot_id": "boot-prev",
                    "item_keys": ["kube-lvl47:done-1"],
                    "count": 1,
                    "dispatched_at": 101.0,
                },
            )
            ledger.record_event(
                kind="proactive_digest_completed",
                lane_id="",
                payload={"digest_id": "digest-completed", "boot_id": "boot-prev"},
            )
            ledger.record_event(
                kind="proactive_digest_dispatched",
                lane_id="",
                payload={
                    "digest_id": "digest-current-boot",
                    "boot_id": "boot-curr",
                    "item_keys": ["dotfiles:dotfiles-123"],
                    "count": 1,
                    "dispatched_at": 150.0,
                },
            )

            first = reconcile_interrupted_proactive_digests(
                ledger,
                current_boot_id="boot-curr",
                dry_run=False,
                now=200.0,
            )
            self.assertEqual(first["aborted_count"], 1)
            self.assertFalse(first["dry_run"])
            self.assertEqual(first["interrupted_digests"][0]["digest_id"], "digest-interrupted")

            aborted_events = ledger.list_events(kind="proactive_digest_aborted")
            self.assertEqual(len(aborted_events), 1)
            self.assertEqual(aborted_events[0].payload["digest_id"], "digest-interrupted")
            self.assertEqual(aborted_events[0].payload["origin_boot_id"], "boot-prev")
            self.assertEqual(aborted_events[0].payload["recovered_on_boot_id"], "boot-curr")
            self.assertEqual(aborted_events[0].payload["item_keys"], ["kube-lvl47:kube-4w2i9"])

            triage_row = ledger.get_proactive_triage("kube-lvl47:done-1")
            self.assertIsNotNone(triage_row)
            assert triage_row is not None
            self.assertEqual(triage_row.verdict, "work")
            self.assertEqual(triage_row.reason, "already triaged")

            second = reconcile_interrupted_proactive_digests(
                ledger,
                current_boot_id="boot-curr",
                dry_run=False,
                now=210.0,
            )
            self.assertEqual(second["aborted_count"], 0)
            self.assertEqual(second["interrupted_digests"], [])
            self.assertEqual(len(ledger.list_events(kind="proactive_digest_aborted")), 1)

    def test_read_boot_id_and_empty_boot_id_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._make_ledger(tmp)
            ledger.record_event(
                kind="proactive_digest_dispatched",
                lane_id="",
                payload={"digest_id": "digest-x", "boot_id": "boot-prev", "item_keys": ["a:b"]},
            )
            with mock.patch("lib.proactive._read_boot_id", return_value=""):
                res = reconcile_interrupted_proactive_digests(ledger, dry_run=False)
            self.assertEqual(res["current_boot_id"], "")
            self.assertEqual(res["aborted_count"], 0)
            self.assertEqual(ledger.list_events(kind="proactive_digest_aborted"), [])

        with mock.patch.object(Path, "read_text", side_effect=[OSError("missing"), "cpu 0 0\nbtime 1700001234\n"]):
            self.assertEqual(_read_boot_id(), "btime-1700001234")


if __name__ == "__main__":
    unittest.main()
