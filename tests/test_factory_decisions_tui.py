"""Tests for the standalone Operator Decisions TUI (`factory-ctl decide --watch`)."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_LIB_PARENT = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib.decisions_tui import (  # noqa: E402
    DecisionsTuiState,
    apply_decision_result,
    decision_target_id,
    handle_decisions_key,
    hydrate_decisions_from_snapshot,
    load_local_decisions_snapshot,
    pending_decisions,
    render_decisions_tui_frame,
)
from lib.ledger import FactoryLedger  # noqa: E402


def _item(idx: int, **extra: object) -> dict[str, object]:
    base: dict[str, object] = {
        "target": f"al-{idx}",
        "kind": "alert",
        "alert_id": f"al-{idx}",
        "lane_id": None,
        "target_agent": "ceo",
        "title": f"Decision number {idx}",
        "body": "1) Yes\n2) No\nRecommended: Option 1",
        "options": [{"key": "1", "label": "Yes"}, {"key": "2", "label": "No"}],
        "recommended_key": "1",
        "created_at": time.time() - 60,
    }
    base.update(extra)
    return base


def _frame_text(state: DecisionsTuiState, w: int = 110, h: int = 30) -> str:
    return "\n".join(ln.text for ln in render_decisions_tui_frame(state, w, h))


class DecisionsTuiTests(unittest.TestCase):
    def test_recent_decision_with_empty_text_renders(self) -> None:
        state = DecisionsTuiState(remote_decisions=[], remote_recent_decisions=[{"lane_id": "demo-1", "option": "1", "decision": "", "delivered": True, "delivery_via": "ceo", "created_at": time.time()}])
        txt = _frame_text(state)
        self.assertIn("RECENT DECISIONS (1)", txt)
        self.assertIn("[Opt 1]", txt)

    def test_selection_stays_visible_in_short_terminal(self) -> None:
        state = DecisionsTuiState(remote_decisions=[_item(i) for i in range(20)], remote_recent_decisions=[])
        render_decisions_tui_frame(state, 100, 12)
        for _ in range(15):
            handle_decisions_key(state, "j")
        txt = _frame_text(state, 100, 12)
        self.assertEqual(state.selected_index, 15)
        self.assertIn("▸ 16.", txt)

        handle_decisions_key(state, "KEY_NPAGE", page_size=5)
        self.assertFalse(state.follow_selection)
        handle_decisions_key(state, "g")
        self.assertTrue(state.follow_selection)
        self.assertIn("▸ 1.", _frame_text(state, 100, 12))

    def test_ceo_permission_and_detail_are_shown(self) -> None:
        state = DecisionsTuiState()
        hydrate_decisions_from_snapshot(state, {"ceo": {"blocked": True, "permission": True, "detail": "approve shell tool\nmore"}, "decisions": [], "recent_decisions": []})
        txt = _frame_text(state)
        self.assertIn("🔑 CEO PERM", txt)
        self.assertIn("CEO: approve shell tool", txt)
        self.assertNotIn("more", txt)

    def test_hydrate_without_decisions_clears_stale_remote_rows(self) -> None:
        state = DecisionsTuiState(remote_decisions=[_item(1)])
        hydrate_decisions_from_snapshot(state, {"alerts": [], "lanes": []})
        self.assertIsNone(state.remote_decisions)
        self.assertEqual(pending_decisions(state), [])

    def test_lane_only_decision_is_hidden_after_submit(self) -> None:
        lane_item = {"target": "demo-lane", "kind": "lane", "alert_id": None, "lane_id": "demo-lane", "title": "Needs you", "body": "?", "options": []}
        state = DecisionsTuiState(remote_decisions=[lane_item, _item(2)])
        handle_decisions_key(state, "d")
        for ch in "go":
            handle_decisions_key(state, ch)
        handle_decisions_key(state, "\n")
        self.assertEqual(state.pending_decision_action, ("", "demo-lane", "", "go"))
        apply_decision_result(state, alert_id="", lane_id="demo-lane", option="", note="go", result={"delivery": "ceo"})
        self.assertEqual([decision_target_id(it) for it in pending_decisions(state)], ["al-2"])
        self.assertIn("Decision sent (ceo): go", state.status_message)

    def test_release_decision_result_drops_release_row(self) -> None:
        rel = {"target": "rel-1", "kind": "release", "alert_id": None, "release_id": "rel-1", "lane_id": None, "title": "DEPLOY?", "body": "", "options": [{"key": "1", "label": "Deploy"}], "target_agent": "deploy"}
        state = DecisionsTuiState(remote_decisions=[rel])
        handle_decisions_key(state, "1")
        handle_decisions_key(state, "\n")
        self.assertEqual(state.pending_decision_action, ("rel-1", "", "1", ""))
        apply_decision_result(state, alert_id="rel-1", lane_id="", option="1", note="", result={"release_id": "rel-1"})
        self.assertEqual(state.remote_decisions, [])

    def test_composer_option_cycle_includes_custom_slot(self) -> None:
        state = DecisionsTuiState(remote_decisions=[_item(1)])
        handle_decisions_key(state, "d")
        self.assertEqual(state.composer_selected_option, 0)
        handle_decisions_key(state, "KEY_UP")
        self.assertIsNone(state.composer_selected_option)
        handle_decisions_key(state, "KEY_UP")
        self.assertEqual(state.composer_selected_option, 1)
        handle_decisions_key(state, "KEY_DOWN")
        self.assertIsNone(state.composer_selected_option)
        handle_decisions_key(state, "KEY_DOWN")
        self.assertEqual(state.composer_selected_option, 0)
        handle_decisions_key(state, "\x1b")
        self.assertFalse(state.composer_open)
        self.assertEqual(state.status_message, "Decision cancelled")

    def test_local_snapshot_loader_reads_ledger_and_permission_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "dec.db")
            ledger.open_alert("Choose", body="1) A\n2) B", source="ceo_notify", dedupe_key="k1")
            ledger.open_alert("CEO needs permission", source="ceo_permission", dedupe_key="hq:ceo_permission")
            snap = load_local_decisions_snapshot(
                ledger_factory=lambda: ledger,
                agent_statuses_fn=lambda: {"p1": "working"},
                ceo_status_fn=lambda: (True, "waiting"),
                fleet_snapshots_fn=None,
                base_max_lanes=3,
                is_master=False,
            )
            self.assertEqual(len(snap.open_alerts), 2)
            self.assertTrue(snap.ceo_blocked)
            self.assertEqual(snap.agent_statuses, {"p1": "working"})
            state = DecisionsTuiState()
            from lib.decisions_tui import apply_local_snapshot

            apply_local_snapshot(state, snap, elapsed_ms=7)
            self.assertTrue(state.ceo_permission)
            self.assertEqual(state.last_refresh_ms, 7)
            titles = [it["title"] for it in pending_decisions(state)]
            self.assertIn("Choose", titles)
            self.assertNotIn("CEO needs permission", titles)

    def test_arrows_hjkl_scroll_and_quit_variants(self) -> None:
        state = DecisionsTuiState(remote_decisions=[_item(1), _item(2)], remote_recent_decisions=[])
        handle_decisions_key(state, "l")
        self.assertEqual(state.selected_index, 1)
        handle_decisions_key(state, "KEY_RIGHT")
        self.assertEqual(state.selected_index, 0)
        handle_decisions_key(state, "h")
        self.assertEqual(state.selected_index, 1)
        handle_decisions_key(state, "J")
        self.assertFalse(state.follow_selection)
        self.assertEqual(state.scroll, 1)
        handle_decisions_key(state, "K")
        self.assertEqual(state.scroll, 0)

        # Composer accepts left/right when input is empty.
        handle_decisions_key(state, "d")
        self.assertEqual(state.composer_selected_option, 0)
        handle_decisions_key(state, "KEY_RIGHT")
        self.assertEqual(state.composer_selected_option, 1)
        handle_decisions_key(state, "KEY_LEFT")
        self.assertEqual(state.composer_selected_option, 0)
        handle_decisions_key(state, "\x1b")

        # Empty pending list: j/k/arrows scroll instead of no-op; Q quits.
        empty = DecisionsTuiState(remote_decisions=[], remote_recent_decisions=[])
        handle_decisions_key(empty, "j")
        self.assertEqual(empty.scroll, 1)
        handle_decisions_key(empty, "KEY_UP")
        self.assertEqual(empty.scroll, 0)
        handle_decisions_key(empty, "G")
        self.assertGreater(empty.scroll, 0)
        quit_flag, _ = handle_decisions_key(empty, "Q")
        self.assertTrue(quit_flag)

    def test_risk_line_uses_warn_style_and_renders_structured_fields(self) -> None:
        from lib.decisions_tui import _body_line_style

        self.assertEqual(_body_line_style("Risk: Low - scoped change"), "warn")
        self.assertEqual(_body_line_style("  risk: Medium"), "warn")
        self.assertEqual(_body_line_style("Recommended: Option 1"), "accent")
        item = _item(
            1,
            body="Goal: Unblock PR\nPR: https://git.butakov.su/org/repo/pulls/42\nBranch: factory/sc-6vp\nRisk: Low\nOptions:\n1) Yes\n2) No\nRecommended: Option 1",
        )
        state = DecisionsTuiState(remote_decisions=[item], remote_recent_decisions=[])
        lines = render_decisions_tui_frame(state, 110, 30)
        risk_lines = [ln for ln in lines if "Risk: Low" in ln.text]
        self.assertTrue(risk_lines)
        self.assertTrue(all(ln.style == "warn" for ln in risk_lines))
        txt = "\n".join(ln.text for ln in lines)
        self.assertIn("PR: https://git.butakov.su/org/repo/pulls/42", txt)


if __name__ == "__main__":
    unittest.main()
