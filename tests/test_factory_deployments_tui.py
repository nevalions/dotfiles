"""Tests for the standalone Factory Deployments TUI (`factory-ctl deployments --watch`)."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_LIB_PARENT = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib import deployments_tui as dt  # noqa: E402
from lib.deployments_tui import (  # noqa: E402
    DeploymentsTuiState,
    handle_deployments_key,
    hydrate_deployments_from_snapshot,
    render_deployments_tui_frame,
)


def _rel(release_id: str, status: str, **extra: object) -> dict[str, object]:
    now = time.time()
    base: dict[str, object] = {
        "release_id": release_id,
        "lane_id": None,
        "issue_id": "",
        "repo_root": "/r/x",
        "repo_name": release_id.split("-")[0],
        "base_branch": "main",
        "commit_sha": "abcdef1234567890",
        "tag": "v1",
        "status": status,
        "ci_state": "success",
        "ci_checks": {},
        "failed_checks": [],
        "risk_flags": [],
        "stages": [{"name": "prod", "cluster": "bay", "namespace": "ns", "overlay": "o", "images": ["img"]}],
        "current_stage_idx": 0,
        "deploy_mode": "manual",
        "created_at": now - 100,
        "updated_at": now - 10,
    }
    base.update(extra)
    return base


def _state(*releases: dict[str, object], auto_fix: bool = False) -> DeploymentsTuiState:
    state = DeploymentsTuiState()
    hydrate_deployments_from_snapshot(
        state,
        {
            "deployments": {"config": {"auto_remediate_failures": auto_fix}, "recent_events": []},
            "releases": list(releases),
            "lanes": [],
            "events": [],
        },
    )
    return state


def _text(state: DeploymentsTuiState, w: int = 120, h: int = 36) -> str:
    return "\n".join(ln.text for ln in render_deployments_tui_frame(state, w, h))


class DeploymentsTuiTests(unittest.TestCase):
    def test_escape_does_not_quit_and_clears_confirm(self) -> None:
        state = _state(_rel("alpha-1", "await_deploy_approval"))
        _text(state)
        handle_deployments_key(state, "d")
        self.assertIsNotNone(state.confirm_action)
        quit_flag, _ = handle_deployments_key(state, "\x1b")
        self.assertFalse(quit_flag)
        self.assertIsNone(state.confirm_action)
        quit_flag, _ = handle_deployments_key(state, "q")
        self.assertTrue(quit_flag)

    def test_fix_composer_does_not_force_over_active_lane_unless_toggled(self) -> None:
        state = _state(
            _rel(
                "alpha-1",
                "rollout_failed",
                remediation={"issue_id": "bd-1", "lane_id": "lane-1", "lane_active": True, "lane_stage": "implement"},
            )
        )
        _text(state)
        handle_deployments_key(state, "f")
        self.assertTrue(state.fix_open)
        self.assertFalse(state.fix_force)
        composer = _text(state)
        self.assertIn("Active fix lane exists: bead=bd-1 lane=lane-1", composer)
        self.assertIn("Enter reuses the active lane", composer)
        handle_deployments_key(state, "\n")
        self.assertFalse(state.pending_action["force"])

        handle_deployments_key(state, "f")
        handle_deployments_key(state, "\x06")
        self.assertIn("Force: ON", _text(state))
        handle_deployments_key(state, "\n")
        self.assertTrue(state.pending_action["force"])

    def test_enabling_auto_fix_requires_confirm_disabling_does_not(self) -> None:
        state = _state(_rel("alpha-1", "rollout_failed"), auto_fix=False)
        _, actions = handle_deployments_key(state, "A")
        self.assertNotIn("action", actions)
        self.assertIn("enable auto-remediation", state.status_message)
        _, actions = handle_deployments_key(state, "A")
        self.assertIn("action", actions)
        self.assertEqual(state.pending_action, {"kind": "toggle_auto_remediate", "enabled": True})

        state_on = _state(_rel("alpha-1", "rollout_failed"), auto_fix=True)
        _, actions = handle_deployments_key(state_on, "A")
        self.assertEqual(state_on.pending_action, {"kind": "toggle_auto_remediate", "enabled": False})

    def test_selection_follows_release_id_across_refresh_reorder(self) -> None:
        a = _rel("alpha-1", "await_deploy_approval")
        b = _rel("beta-2", "deploying")
        state = _state(a, b)
        _text(state)
        handle_deployments_key(state, "j")
        self.assertEqual(state.selected_release_id, "beta-2")
        hydrate_deployments_from_snapshot(
            state,
            {"releases": [_rel("zeta-9", "rollout_failed"), a, b], "lanes": [], "events": []},
        )
        _text(state)
        self.assertEqual(state.selected_release_id, "beta-2")
        self.assertEqual(state.selected_index, 2)
        handle_deployments_key(state, "d")
        self.assertIn("Cannot deploy release in status 'deploying'", state.status_message)

    def test_awaiting_filter_and_status_message_clears(self) -> None:
        state = _state(_rel("alpha-1", "await_deploy_approval"), _rel("beta-2", "rollout_failed"))
        handle_deployments_key(state, "3")
        self.assertEqual(state.view_filter, "awaiting")
        txt = _text(state)
        self.assertIn("[3 Awaiting 1]", txt)
        self.assertIn("SELECTED: alpha-1", txt)
        handle_deployments_key(state, "j")
        self.assertEqual(state.status_message, "")

    def test_left_right_arrows_cycle_view_filter(self) -> None:
        import curses

        state = _state(_rel("alpha-1", "await_deploy_approval"))
        handle_deployments_key(state, curses.KEY_RIGHT)
        self.assertEqual(state.view_filter, "failed")
        handle_deployments_key(state, "KEY_RIGHT")
        self.assertEqual(state.view_filter, "awaiting")
        handle_deployments_key(state, curses.KEY_LEFT)
        handle_deployments_key(state, curses.KEY_LEFT)
        self.assertEqual(state.view_filter, "in_flight")
        handle_deployments_key(state, curses.KEY_LEFT)
        self.assertEqual(state.view_filter, "all")
        handle_deployments_key(state, "f")
        handle_deployments_key(state, curses.KEY_RIGHT)
        self.assertEqual(state.view_filter, "all")
        self.assertEqual(state.fix_target_idx, 1)

    def test_ci_only_releases_are_settled_and_events_render_text(self) -> None:
        from lib.releases import is_release_ci_only, is_release_settled

        ci_only = _rel("ansible-1", "ci_green", stages=[])
        staged_green = _rel("app-2", "ci_green")
        self.assertTrue(is_release_ci_only(ci_only) and is_release_settled(ci_only))
        self.assertTrue(is_release_ci_only({"status": "ci_green", "stages": []}))
        self.assertFalse(is_release_settled(staged_green))

        state = DeploymentsTuiState()
        hydrate_deployments_from_snapshot(
            state,
            {
                "releases": [ci_only, staged_green],
                "lanes": [],
                "events": [
                    {"id": 1, "kind": "release_deploy_started", "lane_id": None, "created_at": time.time() - 60, "payload": {"release_id": "app-2"}},
                    {"id": 2, "kind": "release_deploy_started", "lane_id": None, "created_at": time.time() - 30, "payload": {"release_id": "app-2"}},
                ],
            },
        )
        counts = dt.deployment_counts(state)
        self.assertEqual((counts["in_flight"], counts["ci_only"]), (1, 1))
        narrow = _text(state, 56, 24)
        self.assertIn("[1 Live 1]", narrow)
        self.assertNotIn("('", narrow)
        self.assertEqual(sum(1 for ln in narrow.splitlines() if "deploy started" in ln), 1)
        handle_deployments_key(state, "4")
        self.assertIn("ci-only (no target)", _text(state, 120, 30))

    def test_empty_in_flight_shows_navigation_hint(self) -> None:
        state = _state(_rel("ansible-1", "ci_green", stages=[]))
        handle_deployments_key(state, "1")
        txt = _text(state, 56, 20)
        self.assertIn("Nothing in flight", txt)
        self.assertIn("←/→ views · 4 history (1, 1 CI-only)", txt)

    def test_read_key_decodes_raw_arrow_sequences_and_keeps_lone_escape(self) -> None:
        import curses

        from lib.hq_tui import decode_escape_sequence, read_key

        class FakeScr:
            def __init__(self, data: str) -> None:
                self.buf = [ord(c) for c in data]
                self.timeouts: list[int] = []

            def getch(self) -> int:
                return self.buf.pop(0) if self.buf else -1

            def timeout(self, ms: int) -> None:
                self.timeouts.append(ms)

        cases = {
            "\x1b[C": curses.KEY_RIGHT,
            "\x1b[D": curses.KEY_LEFT,
            "\x1b[A": curses.KEY_UP,
            "\x1b[B": curses.KEY_DOWN,
            "\x1bOC": curses.KEY_RIGHT,
            "\x1bOD": curses.KEY_LEFT,
            "\x1b[1;5C": curses.KEY_RIGHT,
            "\x1b[5~": curses.KEY_PPAGE,
            "\x1b[6~": curses.KEY_NPAGE,
            "\x1b[H": curses.KEY_HOME,
            "\x1b[Z": curses.KEY_BTAB,
        }
        for seq, want in cases.items():
            scr = FakeScr(seq)
            self.assertEqual(read_key(scr, restore_timeout_ms=150), want, repr(seq))
            self.assertEqual(scr.timeouts[-1], 150, "auto-refresh timeout must be restored")
        self.assertEqual(read_key(FakeScr("\x1b")), 27)
        self.assertEqual(read_key(FakeScr("j")), ord("j"))
        self.assertIsNone(decode_escape_sequence("[9x"))

    def test_view_defaults_to_history_when_nothing_in_flight_until_user_picks(self) -> None:
        state = _state(_rel("ansible-1", "ci_green", stages=[]), _rel("kube-2", "skipped", stages=[]))
        txt = _text(state, 100, 24)
        self.assertEqual(state.view_filter, "all")
        self.assertIn("[4 All 2]", txt)
        self.assertIn("SELECTED:", txt)
        handle_deployments_key(state, "KEY_RIGHT")
        self.assertEqual(state.view_filter, "in_flight")
        hydrate_deployments_from_snapshot(state, {"releases": [_rel("app-3", "deploying")], "lanes": [], "events": []})
        _text(state)
        self.assertEqual(state.view_filter, "in_flight")

        live = _state(_rel("app-3", "deploying"), _rel("kube-2", "skipped", stages=[]))
        _text(live)
        self.assertEqual(live.view_filter, "in_flight")

    def test_smooth_list_window_and_line_scroll_keys(self) -> None:
        state = _state(*[_rel(f"repo{i}-{i}", "deploying") for i in range(12)])
        _text(state, 100, 18)
        for _ in range(7):
            handle_deployments_key(state, "j")
            _text(state, 100, 18)
        self.assertGreater(state.list_offset, 0)
        prev_off = state.list_offset
        handle_deployments_key(state, "k")
        _text(state, 100, 18)
        # Moving up one row inside the visible window should not jump list_offset back to 0.
        self.assertEqual(state.list_offset, prev_off)

        # J/K scroll body without losing selected release.
        sel_before = state.selected_release_id
        handle_deployments_key(state, "J")
        self.assertEqual(state.selected_release_id, sel_before)
        self.assertEqual(state.scroll, 1)
        handle_deployments_key(state, "K")
        self.assertEqual(state.scroll, 0)

        # Empty filter: j/k scroll the events view.
        handle_deployments_key(state, "2")
        handle_deployments_key(state, "j")
        self.assertEqual(state.scroll, 1)

    def test_settled_log_tail_read_lazily_once_not_every_frame(self) -> None:
        state = _state(_rel("alpha-1", "deployed", deploy_log_path="/tmp/does-not-matter.log"))
        state.view_filter = "all"
        with mock.patch.object(dt, "read_deploy_log_tail", return_value="line1\nERROR boom") as reader:
            for _ in range(5):
                txt = _text(state)
            self.assertEqual(reader.call_count, 1)
        self.assertIn("ERROR boom", txt)


if __name__ == "__main__":
    unittest.main()
