"""Unit tests for the interactive Spawn Work modal in `hq_tui.py`."""

from __future__ import annotations

import inspect
import sys
import time
import unittest
from pathlib import Path

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_LIB_PARENT = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib.beads import BeadIssue  # noqa: E402
from lib.hq_tui import (  # noqa: E402
    HqTuiState,
    _build_spawn_argv,
    _collect_spawn_repo_options,
    _open_spawn_modal,
    handle_key,
    render_hq_tui_frame,
    render_spawn_modal,
    run_hq_tui,
)
from lib.ledger import AlertRecord, ProactiveProposalRecord  # noqa: E402


def _make_alert(
    alert_id: str,
    *,
    title: str = "Alert title",
    body: str | None = "Alert details",
    issue_id: str = "",
    repo: str = "",
    repo_path: str = "",
    machine: str = "",
    source: str = "kube_watch",
) -> AlertRecord:
    now = time.time()
    return AlertRecord(
        alert_id=alert_id,
        lane_id=None,
        source=source,
        title=title,
        body=body,
        sound=None,
        status="open",
        created_at=now - 30,
        updated_at=now - 10,
        machine=machine,
        issue_id=issue_id,
        repo=repo,
        repo_path=repo_path,
    )


class HqTuiSpawnModalTests(unittest.TestCase):
    def test_dash_alert_without_bead_opens_new_mode_and_builds_argv(self) -> None:
        alert = _make_alert(
            "al-kube-1",
            title="Pod CrashLoopBackOff in bay",
            body="namespace=apps pod=api-0 restarts=12",
            repo="kube-lvl47",
            repo_path="/home/linroot/kube-lvl47",
        )
        state = HqTuiState(active_tab="dash", open_alerts=[alert])

        quit_flag, actions = handle_key(state, "s")
        self.assertFalse(quit_flag)
        self.assertEqual(actions, set())
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "new")
        self.assertFalse(state.spawn_can_toggle_existing)
        self.assertEqual(state.spawn_title, "Pod CrashLoopBackOff in bay")
        self.assertIn("namespace=apps pod=api-0 restarts=12", state.spawn_alert_context)
        self.assertEqual(state.spawn_field, "note")

        for ch in "check logs first":
            handle_key(state, ch)
        self.assertEqual(state.spawn_note, "check logs first")

        target_machine, sub_argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(target_machine, "")
        self.assertEqual(
            sub_argv,
            [
                "--repo",
                "/home/linroot/kube-lvl47",
                "--new",
                "Pod CrashLoopBackOff in bay",
                "--priority",
                "2",
                "--body",
                "Pod CrashLoopBackOff in bay\n\nnamespace=apps pod=api-0 restarts=12",
                "--note",
                "check logs first",
                "--no-focus",
            ],
        )

        quit_flag, actions = handle_key(state, "\n")
        self.assertFalse(quit_flag)
        self.assertFalse(state.spawn_mode)
        self.assertIn("spawn_submit", actions)
        self.assertEqual(state.pending_spawn_action, ("", sub_argv))

    def test_dash_alert_with_bead_opens_existing_mode_and_toggles_new(self) -> None:
        alert = _make_alert(
            "al-renovate-2",
            title="Renovate PR #42 ready",
            body="Bump helm chart to 1.4.0",
            issue_id="kube-42",
            repo="kube-lvl47",
            repo_path="/home/linroot/kube-lvl47",
            machine="vas",
        )
        state = HqTuiState(active_tab="dash", open_alerts=[alert])

        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "existing")
        self.assertTrue(state.spawn_can_toggle_existing)
        self.assertEqual(state.spawn_issue_id, "kube-42")
        self.assertEqual(state.spawn_field, "note")

        for ch in "merge carefully":
            handle_key(state, ch)
        handle_key(state, "\x7f")
        handle_key(state, "y")

        target_machine, sub_argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(target_machine, "vas")
        self.assertEqual(
            sub_argv,
            ["--repo", "/home/linroot/kube-lvl47", "kube-42", "--note", "merge carefully", "--no-focus"],
        )

        # Ctrl+T toggles between existing and new mode while keeping toggle eligibility.
        handle_key(state, "\x14")
        self.assertEqual(state.spawn_kind, "new")
        target_machine_new, new_argv, err_new = _build_spawn_argv(state)
        self.assertIsNone(err_new)
        self.assertEqual(target_machine_new, "vas")
        self.assertIn("--new", new_argv)
        self.assertIn("--note", new_argv)

        handle_key(state, "\x14")
        self.assertEqual(state.spawn_kind, "existing")
        self.assertEqual(state.spawn_field, "note")

    def test_beads_tab_spawn_existing_and_new_with_repo_and_priority(self) -> None:
        issue_open = BeadIssue(
            id="dot-101",
            title="Add HQ spawn modal",
            status="blocked",
            priority=1,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )
        issue_closed = BeadIssue(
            id="dot-102",
            title="Already shipped",
            status="closed",
            priority=2,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )
        issue_remote = BeadIssue(
            id="kube-201",
            title="Fix ingress",
            status="open",
            priority=2,
            repo="kube-lvl47",
            repo_path="vas:/home/linroot/kube-lvl47",
            machine="vas",
        )
        state = HqTuiState(
            active_tab="beads",
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 2,
                "repo_paths": ["/home/linroot/dotfiles", "vas:/home/linroot/kube-lvl47"],
                "issues": [issue_open, issue_closed, issue_remote],
                "status_counts": {"blocked": 1, "closed": 1, "open": 1},
                "errors": {},
            },
            selected_key=("/home/linroot/dotfiles", "dot-101"),
        )

        # `s` on blocked bead opens existing-bead spawn modal.
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "existing")
        self.assertEqual(state.spawn_issue_id, "dot-101")
        for ch in "focus tests":
            handle_key(state, ch)
        mach, argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(mach, "")
        self.assertEqual(argv, ["--repo", "/home/linroot/dotfiles", "dot-101", "--note", "focus tests", "--no-focus"])

        # Esc cancels.
        handle_key(state, "\x1b")
        self.assertFalse(state.spawn_mode)
        self.assertEqual(state.status_message, "Spawn cancelled")

        # `s` on closed bead refuses and stays out of modal.
        state.selected_key = ("/home/linroot/dotfiles", "dot-102")
        handle_key(state, "s")
        self.assertFalse(state.spawn_mode)
        self.assertIn("closed", state.status_message)

        # `n` opens new-bead modal, lets user type title, cycle repo, set priority, and add note.
        state.selected_key = ("/home/linroot/dotfiles", "dot-101")
        handle_key(state, "n")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "new")
        self.assertEqual(state.spawn_field, "title")
        self.assertGreaterEqual(len(state.spawn_repo_options), 2)

        for ch in "Tighten watch":
            handle_key(state, ch)
        handle_key(state, "\t")
        self.assertEqual(state.spawn_field, "repo")
        prev_idx = state.spawn_repo_index
        handle_key(state, "KEY_RIGHT")
        self.assertNotEqual(state.spawn_repo_index, prev_idx)

        handle_key(state, "\t")
        self.assertEqual(state.spawn_field, "priority")
        handle_key(state, "0")
        self.assertEqual(state.spawn_priority, 0)
        handle_key(state, "KEY_RIGHT")
        self.assertEqual(state.spawn_priority, 1)

        handle_key(state, "\t")
        self.assertEqual(state.spawn_field, "note")
        for ch in "urgent":
            handle_key(state, ch)

        mach_n, argv_n, err_n = _build_spawn_argv(state)
        self.assertIsNone(err_n)
        self.assertEqual(mach_n, "vas")
        self.assertEqual(
            argv_n,
            [
                "--repo",
                "/home/linroot/kube-lvl47",
                "--new",
                "Tighten watch",
                "--priority",
                "1",
                "--note",
                "urgent",
                "--no-focus",
            ],
        )

    def test_render_spawn_modal_and_frame_integration(self) -> None:
        state = HqTuiState(active_tab="dash", hq_machine="bay-claw")
        _open_spawn_modal(
            state,
            mode="new",
            source_label="Alert: al-1",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            title="Fix status bar",
            priority=1,
            alert_context="Status line truncated on narrow terminal",
        )
        for ch in "keep ansi colors":
            handle_key(state, ch)

        modal_lines = render_spawn_modal(state, 100, 20)
        modal_text = "\n".join(ln.text for ln in modal_lines)
        self.assertIn("START FACTORY WORK", modal_text)
        self.assertIn("Alert: al-1", modal_text)
        self.assertIn("New bead", modal_text)
        self.assertIn("/home/linroot/dotfiles", modal_text)
        self.assertIn("Fix status bar", modal_text)
        self.assertIn("P1", modal_text)
        self.assertIn("Annotation / Note: keep ansi colors_", modal_text)
        self.assertIn("Ctrl+T", modal_text)

        frame_lines = render_hq_tui_frame(state, 100, 24)
        self.assertEqual(len(frame_lines), 24)
        frame_text = "\n".join(ln.text for ln in frame_lines)
        self.assertIn("START FACTORY WORK", frame_text)
        self.assertIn("Annotation / Note: keep ansi colors_", frame_text)

        # hq_machine routing fallback when selected repo has no explicit machine.
        mach, argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(mach, "bay-claw")
        self.assertIn("--no-focus", argv)

    def test_validation_proactive_proposal_and_run_hq_tui_signature(self) -> None:
        sig = inspect.signature(run_hq_tui)
        self.assertIn("spawn_action_fn", sig.parameters)
        self.assertEqual(sig.parameters["spawn_action_fn"].kind, inspect.Parameter.KEYWORD_ONLY)

        # Empty title blocks submission and keeps modal open.
        state = HqTuiState(active_tab="dash")
        handle_key(state, "n")
        self.assertTrue(state.spawn_mode)
        _, actions = handle_key(state, "\n")
        self.assertEqual(actions, set())
        self.assertTrue(state.spawn_mode)
        self.assertTrue(state.status_message)

        # Proactive proposal on Dash opens existing bead mode.
        now = time.time()
        prop = ProactiveProposalRecord(
            dedupe_key="prop:dot-9",
            kind="ready_bead",
            issue_id="dot-9",
            title="Improve test runner",
            priority=1,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
            recommended_model="inherit",
            tier_reason="P1 ready",
            status="pending",
            delivered=True,
            fallback_target="dash",
            verdict="propose",
            reason="High leverage cleanup",
            alert_id="",
            lane_id="",
            proposed_at=now - 20,
            updated_at=now - 10,
        )
        prop_state = HqTuiState(active_tab="dash", proactive_proposals=[prop])
        opts = _collect_spawn_repo_options(prop_state)
        self.assertEqual(opts, [("dotfiles", "/home/linroot/dotfiles", "")])
        handle_key(prop_state, "s")
        self.assertTrue(prop_state.spawn_mode)
        self.assertEqual(prop_state.spawn_kind, "existing")
        self.assertEqual(prop_state.spawn_issue_id, "dot-9")

    def test_ctrl_t_restores_existing_repo_and_handles_leading_dash_values(self) -> None:
        issue = BeadIssue(
            id="dot-55",
            title="Fix parser",
            status="open",
            priority=2,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )
        state = HqTuiState(
            active_tab="beads",
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 2,
                "repo_paths": ["/home/linroot/dotfiles", "vas:/home/linroot/kube-lvl47"],
                "issues": [issue],
                "status_counts": {"open": 1},
                "errors": {},
            },
            selected_key=("/home/linroot/dotfiles", "dot-55"),
        )
        handle_key(state, "s")
        orig_idx = state.spawn_repo_index
        handle_key(state, "\x14")
        self.assertEqual(state.spawn_kind, "new")
        state.spawn_field = "repo"
        handle_key(state, "KEY_RIGHT")
        self.assertNotEqual(state.spawn_repo_index, orig_idx)
        handle_key(state, "\x14")
        self.assertEqual(state.spawn_kind, "existing")
        self.assertEqual(state.spawn_repo_index, orig_idx)

        state.spawn_note = "- leading dash note"
        _mach, argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertIn("--note=- leading dash note", argv)

        handle_key(state, "\x14")
        state.spawn_title = "- leading dash title"
        _mach2, argv2, err2 = _build_spawn_argv(state)
        self.assertIsNone(err2)
        self.assertIn("--new=- leading dash title", argv2)

    def test_beads_scan_multi_repo_and_unresolved_fail_closed(self) -> None:
        state = HqTuiState(
            active_tab="dash",
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 0,
                "repo_paths": ["/home/linroot/government-tenders", "/home/linroot/thinker"],
                "issues": [],
                "status_counts": {},
                "errors": {
                    "archlinux:thinker": "Error: no beads database found",
                    "bay-claw:portfolio": "Error: no beads database found",
                },
            },
        )
        state.autospawn_repos = [
            {"repo": "government-tenders", "repo_paths": ["/home/linroot/government-tenders"]},
            {"repo": "thinker", "repo_paths": ["/home/linroot/thinker"]},
        ]
        handle_key(state, "s")
        self.assertFalse(state.spawn_mode)
        self.assertIn("beads:", state.expanded_attention)
        self.assertIn("archlinux:thinker", state.status_message)
        self.assertIn("bay-claw:portfolio", state.status_message)
        self.assertIn("sync-beads --dry-run", state.status_message)

        remote_only_err_state = HqTuiState(
            active_tab="dash",
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 0,
                "repo_paths": ["/home/linroot/government-tenders", "/home/linroot/thinker"],
                "issues": [],
                "status_counts": {},
                "errors": {"archlinux:thinker": "Error: no beads database found"},
            },
        )
        remote_only_err_state.autospawn_repos = [
            {"repo": "government-tenders", "repo_paths": ["/home/linroot/government-tenders"]},
            {"repo": "thinker", "repo_paths": ["/home/linroot/thinker"]},
        ]
        handle_key(remote_only_err_state, "s")
        self.assertFalse(remote_only_err_state.spawn_mode)
        self.assertIn("beads:", remote_only_err_state.expanded_attention)
        self.assertIn("archlinux:thinker", remote_only_err_state.status_message)
        self.assertNotIn("government-tenders", remote_only_err_state.status_message)

    def test_beads_scan_single_unambiguous_repo_targets_exact_match(self) -> None:
        state = HqTuiState(
            active_tab="dash",
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 1,
                "repo_paths": ["/home/linroot/government-tenders", "archlinux:/home/linroot/thinker"],
                "issues": [],
                "status_counts": {},
                "errors": {"archlinux:thinker": "Error: no beads database found"},
            },
        )
        state.autospawn_repos = [
            {"repo": "government-tenders", "repo_paths": ["/home/linroot/government-tenders"]},
            {"repo": "thinker", "repo_paths": ["/home/linroot/thinker"]},
        ]
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "new")
        self.assertEqual(state.spawn_source_label, "Beads scan: archlinux:thinker")
        self.assertIn("archlinux:thinker: Error: no beads database found", state.spawn_alert_context)
        self.assertIn("sync-beads --dry-run", state.spawn_alert_context)
        mach, argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(mach, "archlinux")
        self.assertEqual(argv[0:2], ["--repo", "/home/linroot/thinker"])

    def test_unselected_repo_state_validation_rendering_and_cycling(self) -> None:
        state = HqTuiState(active_tab="dash")
        state.autospawn_repos = [
            {"repo": "government-tenders", "repo_paths": ["/home/linroot/government-tenders"]},
            {"repo": "dotfiles", "repo_paths": ["/home/linroot/dotfiles"]},
        ]
        _open_spawn_modal(
            state,
            mode="new",
            source_label="Attention: beads",
            repo="missing-repo",
            title="Fix scan",
            allow_default_repo=False,
        )
        self.assertEqual(state.spawn_repo_index, -1)
        self.assertEqual(state.spawn_field, "repo")
        _mach, argv, err = _build_spawn_argv(state)
        self.assertEqual(argv, [])
        self.assertEqual(err, "Select a target repository before starting work")

        modal_text = "\n".join(ln.text for ln in render_spawn_modal(state, 100, 20))
        self.assertIn("Target Repo: (select repository)", modal_text)
        self.assertNotIn("government-tenders", modal_text)

        handle_key(state, "KEY_RIGHT")
        self.assertEqual(state.spawn_repo_index, 0)
        state.spawn_repo_index = -1
        handle_key(state, "KEY_LEFT")
        self.assertEqual(state.spawn_repo_index, len(state.spawn_repo_options) - 1)


if __name__ == "__main__":
    unittest.main()
