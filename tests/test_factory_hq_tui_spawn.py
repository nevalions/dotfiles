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
from lib.ledger import AlertRecord, LaneRecord, ProactiveProposalRecord  # noqa: E402


def _make_lane(
    lane_id: str,
    *,
    issue_id: str = "dot-42",
    repo_name: str = "dotfiles",
    repo_root: str = "/home/linroot/dotfiles",
    machine: str = "",
    stage: str = "build",
    status: str = "NEEDS_USER",
    orch_pane: str | None = "pane-orch",
    blocker_summary: str | None = "Waiting for guidance",
) -> LaneRecord:
    now = time.time()
    return LaneRecord(
        lane_id=lane_id,
        issue_id=issue_id,
        repo_root=repo_root,
        repo_name=repo_name,
        worktree_path=f"/tmp/wt/{lane_id}",
        branch=f"factory/{issue_id}",
        base_branch="main",
        base_sha="abc123",
        delivery_mode="local_squash",
        delivery_style="direct",
        lane_count=1,
        builder_model="inherit",
        workspace_id=f"ws-{lane_id}",
        orch_pane=orch_pane,
        brain_pane=None,
        build_pane=None,
        pi_run_id=None,
        stage=stage,
        status=status,
        repair_rounds=0,
        finding_counts={},
        ceo_wakes=0,
        human_escalations=1,
        jev_overrides=0,
        first_pass_accept=None,
        last_candidate_sha=None,
        last_ceo_wake_key=None,
        blocker_summary=blocker_summary,
        created_at=now - 120,
        updated_at=now - 30,
        completed_at=None,
        machine=machine,
    )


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

    def test_dash_lane_attention_spawns_without_issue_title_attr(self) -> None:
        lane = _make_lane("lane-dot-42", issue_id="dot-42", status="NEEDS_USER")
        issue = BeadIssue(
            id="dot-42",
            title="Fix dashboard spawn crash",
            status="blocked",
            priority=1,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
        )
        state = HqTuiState(
            active_tab="dash",
            lanes=[lane],
            beads_snapshot={
                "repos_scanned": 1,
                "repos_with_beads": 1,
                "repo_paths": ["/home/linroot/dotfiles"],
                "issues": [issue],
                "status_counts": {"blocked": 1},
                "errors": {},
            },
        )
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "existing")
        self.assertEqual(state.spawn_issue_id, "dot-42")
        self.assertEqual(state.spawn_issue_title, "Fix dashboard spawn crash")
        self.assertEqual(state.spawn_title, "Fix dashboard spawn crash")
        self.assertEqual(state.spawn_priority, 1)

        # Without a matching bead, fall back to alert title, then attention label.
        now = time.time()
        alert = AlertRecord(
            alert_id="al-lane-42",
            lane_id="lane-dot-42",
            source="watchdog",
            title="Lane stalled waiting for input",
            body="Check failed step",
            sound=None,
            status="open",
            created_at=now - 20,
            updated_at=now - 10,
            machine="",
            issue_id="",
            repo="",
            repo_path="",
        )
        state_with_alert = HqTuiState(active_tab="dash", lanes=[lane], open_alerts=[alert])
        handle_key(state_with_alert, "s")
        self.assertTrue(state_with_alert.spawn_mode)
        self.assertEqual(state_with_alert.spawn_kind, "existing")
        self.assertEqual(state_with_alert.spawn_issue_title, "Lane stalled waiting for input")
        self.assertEqual(state_with_alert.spawn_alert_context, "Check failed step")

        # Permission attention item backed by a lane without bead or alert falls back to item label / new mode.
        perm_lane = _make_lane(
            "lane-perm-1",
            issue_id="",
            repo_root="",
            status="RUNNING",
            orch_pane="pane-perm",
            blocker_summary="Approve command",
        )
        state_perm = HqTuiState(
            active_tab="dash",
            lanes=[perm_lane],
            agent_statuses={"pane-perm": "blocked"},
        )
        handle_key(state_perm, "s")
        self.assertTrue(state_perm.spawn_mode)
        self.assertEqual(state_perm.spawn_kind, "new")
        self.assertTrue(state_perm.spawn_title)
        self.assertEqual(state_perm.spawn_alert_context, "Approve command")

    def test_dash_alert_linked_to_lane_spawns_without_issue_title_attr(self) -> None:
        lane = _make_lane(
            "lane-linked-7",
            issue_id="dot-7",
            repo_name="dotfiles",
            repo_root="/home/linroot/dotfiles",
            machine="bay-claw",
            status="RUNNING",
            blocker_summary=None,
        )
        now = time.time()
        alert = AlertRecord(
            alert_id="al-linked-7",
            lane_id="bay-claw:lane-linked-7",
            source="human_notify",
            title="Need review decision",
            body="Two options remain",
            sound=None,
            status="open",
            created_at=now - 20,
            updated_at=now - 10,
            machine="",
            issue_id="",
            repo="",
            repo_path="",
        )
        issue = BeadIssue(
            id="dot-7",
            title="Resolve alert lane lookup",
            status="blocked",
            priority=1,
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="bay-claw",
        )
        state = HqTuiState(
            active_tab="dash",
            lanes=[lane],
            open_alerts=[alert],
            beads_snapshot={
                "repos_scanned": 1,
                "repos_with_beads": 1,
                "repo_paths": ["bay-claw:/home/linroot/dotfiles"],
                "issues": [issue],
                "status_counts": {"blocked": 1},
                "errors": {},
            },
        )
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "existing")
        self.assertEqual(state.spawn_issue_id, "dot-7")
        self.assertEqual(state.spawn_issue_title, "Resolve alert lane lookup")
        self.assertEqual(
            state.spawn_repo_options[state.spawn_repo_index],
            ("bay-claw:dotfiles", "/home/linroot/dotfiles", "bay-claw"),
        )
        target_machine, sub_argv, err = _build_spawn_argv(state)
        self.assertIsNone(err)
        self.assertEqual(target_machine, "bay-claw")
        self.assertEqual(sub_argv, ["--repo", "/home/linroot/dotfiles", "dot-7", "--no-focus"])

        # Without a matching bead, fall back cleanly to the alert title.
        state_no_bead = HqTuiState(active_tab="dash", lanes=[lane], open_alerts=[alert])
        handle_key(state_no_bead, "s")
        self.assertTrue(state_no_bead.spawn_mode)
        self.assertEqual(state_no_bead.spawn_kind, "existing")
        self.assertEqual(state_no_bead.spawn_issue_title, "Need review decision")
        self.assertEqual(state_no_bead.spawn_title, "Need review decision")

    def test_alert_body_bead_refs_auto_resolve_repo(self) -> None:
        alert_paren = _make_alert(
            "al-ref-1",
            title="Proactive follow-up",
            body="Bead: kube-vgq8o.6 (kube-lvl47)\nNeeds review",
            source="proactive_notify",
        )
        alert_pipe = _make_alert(
            "al-ref-2",
            title="Issue escalated",
            body="Issue: dot-99 | Repo: dotfiles\nBlocked on CI",
            source="human_notify",
        )
        state = HqTuiState(active_tab="dash", open_alerts=[alert_paren])
        state.autospawn_repos = [
            {"repo": "agent-ui", "repo_paths": ["/home/linroot/code/agent-ui"]},
            {"repo": "kube-lvl47", "repo_paths": ["/home/linroot/code/kube-lvl47"]},
            {"repo": "dotfiles", "repo_paths": ["/home/linroot/dotfiles"]},
        ]
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_kind, "new")
        self.assertEqual(state.spawn_repo_options[state.spawn_repo_index], ("kube-lvl47", "/home/linroot/code/kube-lvl47", ""))

        state2 = HqTuiState(active_tab="dash", open_alerts=[alert_pipe])
        state2.autospawn_repos = list(state.autospawn_repos)
        handle_key(state2, "s")
        self.assertTrue(state2.spawn_mode)
        self.assertEqual(state2.spawn_repo_options[state2.spawn_repo_index], ("dotfiles", "/home/linroot/dotfiles", ""))

    def test_multi_repo_freshness_alert_auto_resolves_local_first_match(self) -> None:
        alert = _make_alert(
            "alert-9158409efb4c",
            title="2 local repo(s) auto-pull blocked",
            body="Automatic fast-forward pull blocked on: agent-ui (dirty_conflict: edit); purpleflow (diverged: ahead 1).",
            source="git_freshness",
        )
        state = HqTuiState(active_tab="dash", open_alerts=[alert])
        state.autospawn_repos = [
            {"repo": "agent-ui", "repo_paths": ["archlinux:/home/linroot/code/agent-ui", "/home/linroot/code/agent-ui"]},
            {"repo": "purpleflow", "repo_paths": ["/home/linroot/code/purpleflow"]},
            {"repo": "dotfiles", "repo_paths": ["/home/linroot/dotfiles"]},
        ]
        handle_key(state, "s")
        self.assertTrue(state.spawn_mode)
        self.assertEqual(state.spawn_repo_options[state.spawn_repo_index], ("agent-ui", "/home/linroot/code/agent-ui", ""))

    def test_text_inference_priority_boundaries_and_machine_qualifiers(self) -> None:
        state_base_repos = [
            {"repo": "news-writer", "repo_paths": ["/home/linroot/code/news-writer"]},
            {"repo": "news-writer-backend", "repo_paths": ["/home/linroot/code/news-writer-backend"]},
            {"repo": "kube-lvl47", "repo_paths": ["/home/linroot/code/kube-lvl47", "archlinux:/home/linroot/code/kube-lvl47"]},
        ]

        al_boundary = _make_alert(
            "al-bound",
            title="Deploy check",
            body="Failure in news-writer-backend rollout",
            source="human_notify",
        )
        s1 = HqTuiState(active_tab="dash", open_alerts=[al_boundary])
        s1.autospawn_repos = state_base_repos
        handle_key(s1, "s")
        self.assertEqual(
            s1.spawn_repo_options[s1.spawn_repo_index],
            ("news-writer-backend", "/home/linroot/code/news-writer-backend", ""),
        )

        al_title_beats_body = _make_alert(
            "al-title",
            title="Regression in kube-lvl47",
            body="Compare against news-writer logs",
            source="human_notify",
        )
        s2 = HqTuiState(active_tab="dash", open_alerts=[al_title_beats_body])
        s2.autospawn_repos = state_base_repos
        handle_key(s2, "s")
        self.assertEqual(
            s2.spawn_repo_options[s2.spawn_repo_index],
            ("kube-lvl47", "/home/linroot/code/kube-lvl47", ""),
        )

        for sep in ("/", ":"):
            al_qual = _make_alert(
                f"al-qual-{sep}",
                title=f"Check archlinux{sep}kube-lvl47 drift",
                body="Compare with news-writer",
                source="human_notify",
            )
            sq = HqTuiState(active_tab="dash", open_alerts=[al_qual])
            sq.autospawn_repos = state_base_repos
            handle_key(sq, "s")
            self.assertEqual(
                sq.spawn_repo_options[sq.spawn_repo_index],
                ("archlinux:kube-lvl47", "/home/linroot/code/kube-lvl47", "archlinux"),
            )

        al_unmatched = _make_alert(
            "al-none",
            title="Unrelated alert",
            body="Nothing matches known repos",
            source="human_notify",
        )
        s_none = HqTuiState(active_tab="dash", open_alerts=[al_unmatched])
        s_none.autospawn_repos = state_base_repos
        handle_key(s_none, "s")
        self.assertEqual(s_none.spawn_repo_index, -1)
        self.assertEqual(s_none.spawn_field, "repo")

    def test_hq_infra_sources_and_ceo_map_to_dotfiles_when_present(self) -> None:
        from lib.dashboard import AttentionItem
        from lib.hq_tui import _open_spawn_from_attention

        for src in ("ceo_blocked", "proactive_permission", "honcho_not_configured", "agy_watch"):
            al = _make_alert(f"al-{src}", title="HQ event", body="Details without repo name", source=src)
            st = HqTuiState(active_tab="dash", open_alerts=[al])
            st.autospawn_repos = [
                {"repo": "agent-ui", "repo_paths": ["/home/linroot/code/agent-ui"]},
                {"repo": "dotfiles", "repo_paths": ["/home/linroot/dotfiles", "archlinux:/home/linroot/dotfiles"]},
            ]
            handle_key(st, "s")
            self.assertEqual(st.spawn_repo_options[st.spawn_repo_index], ("dotfiles", "/home/linroot/dotfiles", ""))

            st_absent = HqTuiState(active_tab="dash", open_alerts=[al])
            st_absent.autospawn_repos = [{"repo": "agent-ui", "repo_paths": ["/home/linroot/code/agent-ui"]}]
            handle_key(st_absent, "s")
            self.assertEqual(st_absent.spawn_repo_index, -1)

        ceo_item = AttentionItem(
            severity="warn",
            kind="ceo",
            target_id="ceo",
            tab="dash",
            label="CEO needs decision",
            detail="Approve policy change",
            sort_ts=time.time(),
        )
        st_ceo = HqTuiState(active_tab="dash")
        st_ceo.autospawn_repos = [
            {"repo": "agent-ui", "repo_paths": ["/home/linroot/code/agent-ui"]},
            {"repo": "dotfiles", "repo_paths": ["/home/linroot/dotfiles"]},
        ]
        _open_spawn_from_attention(st_ceo, ceo_item)
        self.assertEqual(st_ceo.spawn_repo_options[st_ceo.spawn_repo_index], ("dotfiles", "/home/linroot/dotfiles", ""))

        st_ceo_absent = HqTuiState(active_tab="dash")
        st_ceo_absent.autospawn_repos = [{"repo": "agent-ui", "repo_paths": ["/home/linroot/code/agent-ui"]}]
        _open_spawn_from_attention(st_ceo_absent, ceo_item)
        self.assertEqual(st_ceo_absent.spawn_repo_index, -1)

    def test_repo_options_sorted_and_type_to_filter_cycles_matches(self) -> None:
        state = HqTuiState(active_tab="dash")
        state.autospawn_repos = [
            {"repo": "zeta", "repo_paths": ["archlinux:/home/linroot/code/zeta", "/home/linroot/code/zeta"]},
            {"repo": "alpha", "repo_paths": ["vas:/home/linroot/code/alpha", "/home/linroot/code/alpha"]},
            {"repo": "mid-tool", "repo_paths": ["/home/linroot/code/mid-tool"]},
        ]
        opts = _collect_spawn_repo_options(state)
        self.assertEqual(
            opts,
            [
                ("alpha", "/home/linroot/code/alpha", ""),
                ("mid-tool", "/home/linroot/code/mid-tool", ""),
                ("zeta", "/home/linroot/code/zeta", ""),
                ("archlinux:zeta", "/home/linroot/code/zeta", "archlinux"),
                ("vas:alpha", "/home/linroot/code/alpha", "vas"),
            ],
        )

        _open_spawn_modal(state, mode="new", source_label="Test", title="Filter test", allow_default_repo=False)
        self.assertEqual(state.spawn_repo_index, -1)
        self.assertEqual(state.spawn_field, "repo")
        modal_empty = "\n".join(ln.text for ln in render_spawn_modal(state, 100, 20))
        self.assertIn("Target Repo: (select repository)", modal_empty)
        self.assertIn("type to filter", modal_empty)

        for ch in "alpha":
            handle_key(state, ch)
        self.assertEqual(state.spawn_repo_query, "alpha")
        self.assertEqual(state.spawn_repo_options[state.spawn_repo_index], ("alpha", "/home/linroot/code/alpha", ""))
        modal_filtered = "\n".join(ln.text for ln in render_spawn_modal(state, 100, 20))
        self.assertIn("[alpha_] 2/5", modal_filtered)

        handle_key(state, "KEY_RIGHT")
        self.assertEqual(state.spawn_repo_options[state.spawn_repo_index], ("vas:alpha", "/home/linroot/code/alpha", "vas"))
        handle_key(state, "KEY_RIGHT")
        self.assertEqual(state.spawn_repo_options[state.spawn_repo_index], ("alpha", "/home/linroot/code/alpha", ""))

        handle_key(state, "\x7f")
        self.assertEqual(state.spawn_repo_query, "alph")
        handle_key(state, "\x15")
        self.assertEqual(state.spawn_repo_query, "")

        state.spawn_repo_index = -1
        handle_key(state, "KEY_RIGHT")
        self.assertEqual(state.spawn_repo_index, 0)
        state.spawn_repo_index = -1
        handle_key(state, "KEY_LEFT")
        self.assertEqual(state.spawn_repo_index, len(state.spawn_repo_options) - 1)


if __name__ == "__main__":
    unittest.main()
