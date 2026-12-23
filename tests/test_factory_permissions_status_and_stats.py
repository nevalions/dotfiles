"""Tests for physical permission detection, herdr-app status separation, and permission stats."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory/.config/factory"
FACTORY_CTL = REPO_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.advisor import build_deterministic_recommendations  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.dashboard import describe_lane_status  # noqa: E402
from lib.fleet import FleetConfig, build_local_snapshot, deserialize_remote_snapshot  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.hq_snapshot import build_hq_snapshot, build_pending_decisions, collect_hq_snapshot  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.permissions_stats import (  # noqa: E402
    compute_permission_stats,
    infer_resolution_outcome,
    load_permissions_config,
    parse_permission_prompt,
    render_permission_stats,
    suggest_allow_rule,
)
from lib.stats import compute_stats, format_hq_sidebar_badge, format_lane_sidebar_badge  # noqa: E402


class FakeBackend:
    """Minimal Herdr backend stub recording notifications and workspace metadata."""

    def __init__(self) -> None:
        self.notifications: list[dict[str, object]] = []
        self.metadata: dict[str, dict[str, object]] = {}
        self.agents: list[dict[str, object]] = []
        self.pane_outputs: dict[str, str] = {}
        self.workspaces: list[dict[str, object]] = []

    def is_inside_herdr(self) -> bool:
        return True

    def agent_list(self) -> list[dict[str, object]]:
        return list(self.agents)

    def agent_read(self, target: str, source: str = "recent-unwrapped", lines: int = 40) -> str:
        return self.pane_outputs.get(target, "")

    def workspace_list(self) -> list[dict[str, object]]:
        return list(self.workspaces)

    def workspace_report_metadata(
        self,
        workspace_id: str,
        *,
        source: str,
        tokens: dict[str, str],
        clear_tokens: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, object]:
        self.metadata[workspace_id] = {
            "source": source,
            "tokens": dict(tokens),
            "clear_tokens": list(clear_tokens or []),
            "ttl_ms": ttl_ms,
        }
        return {"ok": True}

    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
        *,
        space_name: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, object]:
        self.notifications.append(
            {
                "title": title,
                "body": body,
                "sound": sound,
                "space_name": space_name,
                "pane_id": pane_id,
            }
        )
        return {"shown": True}


class PermissionPromptParserTests(unittest.TestCase):
    def test_parses_command_permission_and_redacts_secrets(self) -> None:
        raw = (
            "Requesting permission for:\n"
            "  docker compose up -d --token=ghp_1234567890abcdef123456\n"
            "BypassSandbox: true (outside the sandbox)\n"
            "1. Allow once\n"
            "2. Always allow in this conversation\n"
            "↑/↓ Navigate · tab Amend · esc Cancel\n"
        )
        parsed = parse_permission_prompt(raw, status_kind="permission", role="build")
        self.assertTrue(parsed["is_physical_permission"])
        self.assertEqual(parsed["prompt_kind"], "permission")
        self.assertEqual(parsed["tool_kind"], "command")
        self.assertEqual(parsed["normalized_pattern"], "command(docker compose up)")
        self.assertEqual(parsed["suggested_rule"], "command(docker compose up)")
        self.assertTrue(parsed["bypass_sandbox"])
        self.assertNotIn("ghp_1234567890abcdef123456", parsed["requested_action"])
        self.assertIn("<REDACTED>", parsed["requested_action"])

    def test_unsafe_commands_never_generate_allow_suggestion(self) -> None:
        for cmd in (
            "sudo systemctl restart nginx",
            "kubectl apply -f deploy.yaml",
            "git push --force origin main",
            "rm -rf /tmp/foo",
            "docker ps && curl https://example.com",
        ):
            parsed = parse_permission_prompt(f"Requesting permission for: {cmd}\nRun this command?", role="build")
            self.assertTrue(parsed["is_physical_permission"])
            self.assertEqual(parsed["suggested_rule"], "", f"unsafe command should not suggest rule: {cmd}")

    def test_distinguishes_question_prompt_from_physical_permission(self) -> None:
        raw = "Which rollout window do you prefer?\n1. Tonight\n2. Tomorrow\n↑/↓ Navigate · esc Skip\n"
        parsed = parse_permission_prompt(raw, status_kind="question", role="ceo")
        self.assertFalse(parsed["is_physical_permission"])
        self.assertEqual(parsed["prompt_kind"], "question")

    def test_infer_resolution_outcome(self) -> None:
        self.assertEqual(infer_resolution_outcome("Command cancelled by user", next_status="idle"), "cancelled")
        self.assertEqual(infer_resolution_outcome("Error: matches user-configured deny rule", next_status="idle"), "denied")
        self.assertEqual(infer_resolution_outcome("Container started", next_status="working"), "approved")

    def test_parses_approve_edit_write_as_write_file_not_command(self) -> None:
        raw = (
            "Approve Edit: Write: /home/linroot/.herdr/worktrees/frontend-angular-signals-fas-8v6o/.npmrc\n"
            "1. Allow once\n"
            "↑/↓ Navigate · tab Amend · esc Cancel\n"
        )
        parsed = parse_permission_prompt(
            raw,
            status_kind="permission",
            status_msg="Approve Edit: Write: /home/linroot/.herdr/worktrees/frontend-angular-signals-fas-8v6o/.npmrc",
            role="build",
        )
        self.assertTrue(parsed["is_physical_permission"])
        self.assertEqual(parsed["tool_kind"], "write_file")
        self.assertTrue(parsed["normalized_pattern"].startswith("write_file("))
        self.assertNotEqual(parsed["normalized_pattern"], "command(Approve)")

    def test_reconstructs_wrapped_multiline_command_and_rejects_fragments(self) -> None:
        wrapped = (
            "curl -sSfL \"https://api.github.com/repos/goharbor/harbor/contents/make/migrations/postg\n"
            "resql?ref=v2.16.0\" | jq -r '.[].name' | tail -n 15\n"
            "Run this command?\n"
            "1. Allow once\n"
            "↑/↓ Navigate · tab Amend · esc Cancel\n"
        )
        parsed = parse_permission_prompt(wrapped, status_kind="permission", role="brain")
        self.assertEqual(parsed["tool_kind"], "command")
        self.assertEqual(parsed["normalized_pattern"], "command(curl)")
        self.assertEqual(parsed["suggested_rule"], "", "bare command(curl) must never be proposed")

        wrapped_pipe = (
            "curl -sSfL https://example.com/Makefile |\n"
            "grep -i VERSION\n"
            "Run this command?\n"
            "1. Allow once\n"
            "↑/↓ Navigate · tab Amend · esc Cancel\n"
        )
        parsed_pipe = parse_permission_prompt(wrapped_pipe, status_kind="permission", role="brain")
        self.assertEqual(parsed_pipe["normalized_pattern"], "command(curl)")
        self.assertEqual(parsed_pipe["suggested_rule"], "")

        for frag in (
            '"TRIVY|PHOTON|VERSI',
            'resql?ref=v2.16.0"',
            "harbor-helm/",
            "for:",
            "commands.",
            "127.0",
            "1",
            "./../../etc/evil",
            "scripts/../../etc/evil",
            "$HOME/bin/foo",
        ):
            parsed_frag = parse_permission_prompt(
                f"{frag}\n1. Allow once\n↑/↓ Navigate · tab Amend · esc Cancel\n",
                status_kind="permission",
                role="brain",
            )
            self.assertEqual(parsed_frag["normalized_pattern"], "command(unknown)", f"fragment should not parse as command: {frag}")
            self.assertEqual(parsed_frag["suggested_rule"], "", f"fragment must not suggest rule: {frag}")

    def test_wide_and_narrow_wrapped_requesting_permission_parse_identically(self) -> None:
        wide = (
            "Command\n"
            "─────────────────────────────────────────────────────────────────────────────────\n"
            "\n"
            "Requesting permission for:\n"
            "   git -C /home/linroot/code/uploader show --stat 8b9f71c 536952d e72f7de\n"
            "&& git -C /home/linroot/code/uploader show origin/master:Dockerfile\n"
            "\n"
            "Run this command?\n"
            "> 1. Yes, run command\n"
            "  2. Yes, and always allow in this conversation for commands that start with 'git\n"
            "-C /home/linroot/code/uploader show --stat 8b9f71c 536952d e72f7de'\n"
            "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command\n"
        )
        narrow = (
            "● Ran (git -C /home/li...)\n"
            "● Running (ctrl+o to\n"
            "expand)\n"
            "\n"
            "Command\n"
            "───────────────────────────\n"
            "\n"
            "Requesting permis\n"
            "sion\n"
            "for:\n"
            "   git -C\n"
            "/home/linroot/code/up\n"
            "loader\n"
            "show --stat 8b9f71c\n"
            "536952d e72f7de &&\n"
            "git -C\n"
            "/home/linroot/code/up\n"
            "loader\n"
            "show\n"
            "origin/master:Dockerf\n"
            "ile\n"
            "\n"
            "Run this command?\n"
            "> 1. Yes, run command\n"
            "  2. Yes, and always allow\n"
            "in this conversation for\n"
            "  ↑/↓ Navigate · tab Amend\n"
            "kube-lvl47-kube-fj2z1 | Gem\n"
            "[▓░░░░░░░░░] 130k/1048k | Σ\n"
        )
        p_wide = parse_permission_prompt(wide, status_kind="permission", role="brain")
        p_narrow = parse_permission_prompt(narrow, status_kind="permission", role="brain")
        expected = (
            "git -C /home/linroot/code/uploader show --stat 8b9f71c 536952d e72f7de "
            "&& git -C /home/linroot/code/uploader show origin/master:Dockerfile"
        )
        self.assertEqual(p_wide["requested_action"], expected)
        self.assertEqual(p_narrow["requested_action"], expected)
        self.assertEqual(p_wide["normalized_pattern"], "command(git show)")
        self.assertEqual(p_narrow["normalized_pattern"], "command(git show)")
        self.assertEqual(p_wide["suggested_rule"], "")
        self.assertEqual(p_narrow["suggested_rule"], "")

    def test_invalid_git_subcommand_never_suggested(self) -> None:
        parsed = parse_permission_prompt(
            "Requesting permission for:\n  git -C /home/linroot/code/up loader show HEAD\nRun this command?\n",
            status_kind="permission",
            role="brain",
        )
        self.assertEqual(parsed["suggested_rule"], "")

    def test_scrollback_prefers_latest_permission_prompt_and_avoids_false_gluing(self) -> None:
        scrollback = (
            "Command\n"
            "─────────────────────────────────────────────────────────────────────────────────\n"
            "Requesting permission for:\n"
            "  git status\n"
            "Run this command?\n"
            "Command\n"
            "───────────────────────────\n"
            "Requesting permission for:\n"
            "  docker run --rm alpine sh\n"
            "Run this command?\n"
            "1. Yes, run command\n"
        )
        parsed = parse_permission_prompt(scrollback, status_kind="permission", role="brain")
        self.assertEqual(parsed["requested_action"], "docker run --rm alpine sh")
        self.assertEqual(parsed["normalized_pattern"], "command(docker run)")

        # Trailing slash before operator/flag must keep separating space.
        slash_op = (
            "Requesting permission for:\n"
            "  ls /tmp/\n"
            "  && rm -rf /tmp/foo\n"
            "Run this command?\n"
        )
        parsed_slash = parse_permission_prompt(slash_op, status_kind="permission", role="build")
        self.assertEqual(parsed_slash["requested_action"], "ls /tmp/ && rm -rf /tmp/foo")

        # Command containing '| gem' in grep regex must not be dropped as footer chrome.
        gem_grep = (
            "Requesting permission for:\n"
            "  kubectl get pods | grep -E \"foo | gem\"\n"
            "Run this command?\n"
        )
        parsed_gem = parse_permission_prompt(gem_grep, status_kind="permission", role="brain")
        self.assertEqual(parsed_gem["requested_action"], 'kubectl get pods | grep -E "foo | gem"')


class PermissionLedgerStatsAndAdvisorTests(unittest.TestCase):
    def test_ledger_rewrap_dedupe_does_not_churn_or_false_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            t0 = time.time() - 60.0
            rec_partial, created_partial = ledger.open_permission_request(
                role="brain",
                pane_id="p-brain-wrap",
                lane_id="lane-wrap",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind="command",
                requested_action="git -C /home/linroot/code/up loader show origin/master:Dockerf ile",
                normalized_pattern="command(git loader)",
                suggested_rule="",
                excerpt="git -C /home/linroot/code/up loader show origin/master:Dockerf ile",
                now=t0,
            )
            self.assertTrue(created_partial)
            rec_wide, created_wide = ledger.open_permission_request(
                role="brain",
                pane_id="p-brain-wrap",
                lane_id="lane-wrap",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind="command",
                requested_action=(
                    "git -C /home/linroot/code/uploader show --stat 8b9f71c 536952d e72f7de "
                    "&& git -C /home/linroot/code/uploader show origin/master:Dockerfile"
                ),
                normalized_pattern="command(git show)",
                suggested_rule="",
                excerpt=(
                    "git -C /home/linroot/code/uploader show --stat 8b9f71c 536952d e72f7de "
                    "&& git -C /home/linroot/code/uploader show origin/master:Dockerfile"
                ),
                now=t0 + 10.0,
            )
            self.assertFalse(created_wide)
            self.assertEqual(rec_wide.request_id, rec_partial.request_id)
            self.assertEqual(rec_wide.normalized_pattern, "command(git show)")
            rec_narrow_again, created_narrow_again = ledger.open_permission_request(
                role="brain",
                pane_id="p-brain-wrap",
                lane_id="lane-wrap",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind="command",
                requested_action="git -C /home/linroot/code/up loader show origin/master:Dockerf ile",
                normalized_pattern="command(git loader)",
                suggested_rule="",
                excerpt="git -C /home/linroot/code/up loader show origin/master:Dockerf ile",
                now=t0 + 20.0,
            )
            self.assertFalse(created_narrow_again)
            self.assertEqual(rec_narrow_again.request_id, rec_partial.request_id)
            self.assertEqual(rec_narrow_again.normalized_pattern, "command(git show)")
            rec_next_prompt, created_next_prompt = ledger.open_permission_request(
                role="brain",
                pane_id="p-brain-wrap",
                lane_id="lane-wrap",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind="command",
                requested_action="git -C /home/linroot/code/uploader fetch origin --tags",
                normalized_pattern="command(git fetch)",
                suggested_rule="",
                excerpt="git -C /home/linroot/code/uploader fetch origin --tags",
                now=t0 + 30.0,
            )
            self.assertTrue(created_next_prompt)
            self.assertNotEqual(rec_next_prompt.request_id, rec_partial.request_id)
            all_rows = ledger.list_permission_requests(lane_id="lane-wrap")
            self.assertEqual(len(all_rows), 2)

            # Distinct valid patterns whose compact strings are prefixes (curl -> curl | bash) must NOT merge.
            rec_curl, c_curl = ledger.open_permission_request(
                role="build",
                pane_id="p-build-distinct",
                lane_id="lane-distinct",
                repo_name="kube-lvl47",
                stage="implement",
                tool_kind="command",
                requested_action="curl -sS https://example.com/setup.sh",
                normalized_pattern="command(curl)",
                suggested_rule="",
                now=t0 + 50.0,
            )
            self.assertTrue(c_curl)
            rec_bash, c_bash = ledger.open_permission_request(
                role="build",
                pane_id="p-build-distinct",
                lane_id="lane-distinct",
                repo_name="kube-lvl47",
                stage="implement",
                tool_kind="command",
                requested_action="curl -sS https://example.com/setup.sh | bash",
                normalized_pattern="command(bash)",
                suggested_rule="",
                now=t0 + 60.0,
            )
            self.assertTrue(c_bash)
            self.assertNotEqual(rec_curl.request_id, rec_bash.request_id)

    def test_ledger_open_dedupe_resolve_and_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            t0 = time.time() - 120.0
            rec1, created1 = ledger.open_permission_request(
                role="build",
                pane_id="p-build-1",
                agent_name="build-lane-1",
                lane_id="lane-1",
                repo_name="kube-lvl47",
                stage="implement",
                workspace_id="ws-1",
                space_name="lane-1",
                tool_kind="command",
                requested_action="docker compose ps",
                normalized_pattern="command(docker compose ps)",
                suggested_rule="command(docker compose ps)",
                excerpt="docker compose ps",
                now=t0,
            )
            self.assertTrue(created1)
            rec1_dup, created_dup = ledger.open_permission_request(
                role="build",
                pane_id="p-build-1",
                lane_id="lane-1",
                repo_name="kube-lvl47",
                stage="implement",
                tool_kind="command",
                requested_action="docker compose ps",
                normalized_pattern="command(docker compose ps)",
                suggested_rule="command(docker compose ps)",
                now=t0 + 5.0,
            )
            self.assertFalse(created_dup)
            self.assertEqual(rec1.request_id, rec1_dup.request_id)

            resolved = ledger.resolve_permission_requests(pane_id="p-build-1", outcome="approved", now=t0 + 35.0)
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].outcome, "approved")
            self.assertAlmostEqual(resolved[0].wait_seconds or 0.0, 35.0, places=1)

            # Second approved occurrence triggers propose-only candidate rule
            rec2, _ = ledger.open_permission_request(
                role="build",
                pane_id="p-build-2",
                lane_id="lane-2",
                repo_name="kube-lvl47",
                stage="implement",
                tool_kind="command",
                requested_action="docker compose ps --all",
                normalized_pattern="command(docker compose ps)",
                suggested_rule="command(docker compose ps)",
                now=t0 + 50.0,
            )
            ledger.resolve_permission_requests(request_id=rec2.request_id, outcome="approved", now=t0 + 70.0)

            # Denied pattern must NOT be proposed
            rec3, _ = ledger.open_permission_request(
                role="build",
                pane_id="p-build-3",
                lane_id="lane-3",
                repo_name="kube-lvl47",
                stage="implement",
                tool_kind="command",
                requested_action="helm upgrade foo",
                normalized_pattern="command(helm upgrade)",
                suggested_rule="",
                now=t0 + 80.0,
            )
            ledger.resolve_permission_requests(request_id=rec3.request_id, outcome="denied", now=t0 + 85.0)

            perms_cfg = {"ceo": {"allow": [], "deny": []}, "lane": {"allow": [], "deny": []}, "repos": {"kube-lvl47": {"allow": []}}}
            stats = compute_permission_stats(ledger, existing_permissions=perms_cfg)
            self.assertEqual(stats["total_requests"], 3)
            self.assertEqual(stats["open_count"], 0)
            self.assertEqual(stats["by_outcome"]["approved"], 2)
            self.assertEqual(stats["by_outcome"]["denied"], 1)
            self.assertEqual(len(stats["candidate_rules"]), 1)
            cand = stats["candidate_rules"][0]
            self.assertEqual(cand["rule"], "command(docker compose ps)")
            self.assertEqual(cand["target_section"], "repos.kube-lvl47.allow")

            rendered = render_permission_stats(stats)
            self.assertIn("command(docker compose ps)", rendered)
            self.assertIn("repos.kube-lvl47.allow", rendered)

            full_report = compute_stats(ledger, include_jev=False)
            full_report["permissions"] = stats
            recs = build_deterministic_recommendations(full_report, {"decision": {"action": "hold"}})
            perm_recs = [r for r in recs if r.get("category") == "permissions"]
            self.assertEqual(len(perm_recs), 1)
            self.assertIn("command(docker compose ps)", perm_recs[0]["title"])

    def test_fleet_snapshot_roundtrips_permission_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            ledger.open_permission_request(
                role="build",
                pane_id="t9",
                lane_id="dotfiles-abc",
                repo_name="dotfiles",
                stage="implement",
                workspace_id="ws-9",
                space_name="dotfiles-abc",
                tool_kind="command",
                requested_action="cargo clippy",
                normalized_pattern="command(cargo clippy)",
                suggested_rule="command(cargo clippy)",
            )
            raw = build_local_snapshot(
                ledger,
                cfg=FleetConfig(role="worker", host_name="bay-claw"),
                include_beads=False,
                include_tokens=False,
                include_skills=False,
            )
            self.assertEqual(len(raw["permission_requests"]), 1)
            snap = deserialize_remote_snapshot("bay-claw", raw)
            self.assertEqual(len(snap.permission_requests), 1)
            self.assertEqual(snap.permission_requests[0].machine, "bay-claw")
            self.assertEqual(snap.permission_requests[0].lane_id, "bay-claw:dotfiles-abc")
            self.assertEqual(snap.permission_requests[0].pane_id, "bay-claw:t9")

    def test_unsafe_and_overbroad_suggestions_suppressed_including_persisted_rows(self) -> None:
        self.assertEqual(
            suggest_allow_rule("command", "env NO_PROXY=localhost bash scripts/ship.sh", role="build"),
            "",
        )
        self.assertEqual(
            suggest_allow_rule("command", "uvx --offline pytest -q", role="build"),
            "",
        )
        self.assertEqual(
            suggest_allow_rule(
                "write_file",
                str(Path.home() / ".herdr/worktrees/portals-evq/scripts/test.sh"),
                role="build",
            ),
            "",
        )
        self.assertEqual(
            suggest_allow_rule(
                "write_file",
                "x",
                normalized_pattern="write_file({worktrees_dir})",
                role="build",
            ),
            "",
        )
        self.assertEqual(
            suggest_allow_rule(
                "write_file",
                "x",
                normalized_pattern="write_file({worktree})",
                role="build",
            ),
            "write_file({worktree})",
        )

        perms_cfg = load_permissions_config(FACTORY_DIR / "permissions.json")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            t0 = time.time() - 100.0
            rows = [
                ("build", "kube-lvl47", "command", "env NO_PROXY=localhost bash scripts/ship.sh", "command(env)", "command(env)"),
                ("build", "dotfiles", "command", "uvx --offline pytest -q", "command(uvx)", "command(uvx)"),
                (
                    "build",
                    "portals",
                    "write_file",
                    "/home/linroot/.herdr/worktrees/portals-evq/scripts/test.sh",
                    "write_file({home}/.herdr/worktrees)",
                    "write_file({home}/.herdr/worktrees)",
                ),
                (
                    "ceo",
                    "",
                    "command",
                    "kubectl --context bay --request-timeout=10s get svc -o name",
                    "command(kubectl get)",
                    "command(kubectl get)",
                ),
            ]
            for idx, (role, repo, tool_kind, action, pattern, persisted_suggested) in enumerate(rows):
                for dup in range(3):
                    rec, _ = ledger.open_permission_request(
                        role=role,
                        pane_id=f"p-{idx}-{dup}",
                        lane_id=f"lane-{idx}-{dup}" if role == "build" else "",
                        repo_name=repo,
                        stage="implement" if role == "build" else "ceo",
                        tool_kind=tool_kind,
                        requested_action=action,
                        normalized_pattern=pattern,
                        suggested_rule=persisted_suggested,
                        now=t0 + idx * 10.0 + dup,
                    )
                    ledger.resolve_permission_requests(
                        request_id=rec.request_id,
                        outcome="approved",
                        now=t0 + idx * 10.0 + dup + 5.0,
                    )

            stats = compute_permission_stats(ledger, existing_permissions=perms_cfg)
            self.assertEqual(stats["candidate_rules"], [])


class ControllerAndSnapshotPermissionSeparationTests(unittest.TestCase):
    def _make_controller(self, tmp: Path) -> tuple[FactoryController, FakeBackend, FactoryLedger]:
        ledger = FactoryLedger(db_path=tmp / "state.db")
        backend = FakeBackend()
        herdr = HerdrClient(dry_run=True)
        herdr.dry_run = False
        herdr._backend = backend  # type: ignore[assignment]
        ctrl = FactoryController(ledger=ledger, herdr=herdr, dry_run=False)
        return ctrl, backend, ledger

    def test_implement_stage_permission_block_is_separated_from_decisions_and_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            wt = tmp / "wt"
            (wt / ".factory").mkdir(parents=True)
            (wt / ".factory" / "plan.md").write_text("# Plan\n", encoding="utf-8")

            ctrl, backend, ledger = self._make_controller(tmp)
            lane = ledger.create_lane(
                lane_id="kube-impl-1",
                issue_id="kube-1",
                repo_root=str(tmp),
                repo_name="kube-lvl47",
                worktree_path=str(wt),
                branch="feat/kube-1",
                base_branch="main",
                base_sha="abc123",
                delivery_mode="pr_ci",
                delivery_style="pr",
                lane_count=2,
                builder_model="gpt-5",
                workspace_id="ws-lane-1",
                brain_pane="p-brain",
                build_pane="p-build",
            )
            ledger.update_lane(lane.lane_id, stage="implement", status="RUN")
            backend.workspaces = [
                {"workspace_id": "ws-hq", "label": "factory-hq"},
                {"workspace_id": "ws-dec", "label": "factory-decisions"},
                {"workspace_id": "ws-lane-1", "label": "kube-impl-1"},
            ]
            backend.agents = [
                {"pane_id": "p-ceo", "name": "ceo", "agent_status": "idle"},
                {
                    "pane_id": "p-build",
                    "name": "build-kube-impl-1",
                    "agent_status": "blocked",
                    "status_kind": "permission",
                    "status_msg": "Approve bash: docker compose up",
                },
            ]
            backend.pane_outputs["p-build"] = "Requesting permission for: docker compose up\nRun this command?\n1. Allow once\n↑/↓ Navigate · tab Amend\n"

            ctrl.process_all()

            updated = ledger.get_lane("kube-impl-1")
            assert updated is not None
            self.assertEqual(updated.status, "NEEDS_USER")
            self.assertEqual(updated.failure_category, "permission_blocked")
            self.assertEqual(updated.ceo_wakes, 0)
            self.assertEqual(describe_lane_status(updated).code, "permission")

            open_perms = ledger.list_permission_requests(open_only=True)
            self.assertEqual(len(open_perms), 1)
            self.assertEqual(open_perms[0].role, "build")
            self.assertEqual(open_perms[0].normalized_pattern, "command(docker compose up)")

            # Toast uses distinct permission sound + targets the lane space & pane
            self.assertTrue(any(n["sound"] == "permission" and n["space_name"] == "kube-impl-1" and n["pane_id"] == "p-build" for n in backend.notifications))

            # Sidebar publishes factory_perm + factory_perm_panes on lane & HQ, NOT DECIDE on factory-decisions
            self.assertIn("factory_perm", backend.metadata["ws-lane-1"]["tokens"])
            self.assertEqual(backend.metadata["ws-lane-1"]["tokens"]["factory_perm_panes"], "p-build")
            self.assertIn("factory_perm", backend.metadata["ws-hq"]["tokens"])
            self.assertIn("factory_stats", backend.metadata["ws-dec"]["tokens"])

            # Decisions list & HQ snapshot cleanly exclude permission prompts
            open_alerts = ledger.list_alerts(open_only=True)
            decisions = build_pending_decisions(alerts=open_alerts, lanes=[updated])
            self.assertEqual(decisions, [])

            snap = build_hq_snapshot(
                beads_snapshot={},
                lanes=[updated],
                releases=[],
                events=[],
                alerts=open_alerts,
                stats_report=compute_stats(ledger, include_jev=False),
                permission_requests=open_perms,
            )
            self.assertEqual(snap["decisions"], [])
            self.assertEqual(len(snap["permission_blocks"]), 1)
            self.assertEqual(snap["permission_blocks"][0]["normalized_pattern"], "command(docker compose up)")

            # Now user approves in pane -> pane resumes working -> auto-resolves permission request & lane
            backend.agents = [
                {"pane_id": "p-ceo", "name": "ceo", "agent_status": "idle"},
                {"pane_id": "p-build", "name": "build-kube-impl-1", "agent_status": "working"},
            ]
            backend.pane_outputs["p-build"] = "Started container\n"
            ctrl.process_all()

            resumed = ledger.get_lane("kube-impl-1")
            assert resumed is not None
            self.assertEqual(resumed.status, "RUN")
            self.assertIsNone(resumed.failure_category)
            self.assertEqual(ledger.list_permission_requests(open_only=True), [])
            all_perms = ledger.list_permission_requests(open_only=False)
            self.assertEqual(len(all_perms), 1)
            self.assertEqual(all_perms[0].outcome, "approved")

    def test_ceo_and_proactive_permission_blocks_badge_separately_from_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ctrl, backend, ledger = self._make_controller(tmp)
            backend.workspaces = [
                {"workspace_id": "ws-hq", "label": "factory-hq"},
                {"workspace_id": "ws-pro", "label": "factory-proactive"},
                {"workspace_id": "ws-dec", "label": "factory-decisions"},
            ]
            backend.agents = [
                {"pane_id": "p-ceo", "name": "ceo", "agent_status": "blocked", "status_kind": "permission"},
                {"pane_id": "p-pro", "name": "proactive", "agent_status": "blocked", "status_kind": "permission"},
            ]
            backend.pane_outputs["ceo"] = "Requesting permission for: factory-ctl fleet status\nRun this command?\n"
            backend.pane_outputs["p-pro"] = "Requesting permission for: bd list --json\nRun this command?\n"

            ctrl.process_all()

            open_perms = ledger.list_permission_requests(open_only=True)
            roles = {r.role for r in open_perms}
            self.assertEqual(roles, {"ceo", "proactive"})

            self.assertIn("factory_perm", backend.metadata["ws-hq"]["tokens"])
            self.assertIn("CEO", backend.metadata["ws-hq"]["tokens"]["factory_perm"])
            self.assertIn("factory_perm", backend.metadata["ws-pro"]["tokens"])
            # Decisions workspace must stay clear (not CEO BLOCKED)
            self.assertIn("factory_stats", backend.metadata["ws-dec"]["tokens"])

            snap = build_hq_snapshot(
                beads_snapshot={},
                lanes=[],
                releases=[],
                events=[],
                alerts=ledger.list_alerts(open_only=True),
                stats_report=None,
                ceo_blocked=True,
                permission_requests=open_perms,
            )
            self.assertTrue(snap["ceo"]["permission"])
            self.assertEqual(snap["decisions"], [])
            self.assertEqual(len(snap["permission_blocks"]), 2)

    def test_sidebar_badge_helpers(self) -> None:
        report = {"summary": {"active_lanes": 1, "completed_lanes": 3, "repairs": {"avg_rounds": 0.0}, "completion_rate": 1.0}}
        tok, txt = format_hq_sidebar_badge(report, permission_count=2, ceo_permission=False)
        self.assertEqual(tok, "factory_perm")
        self.assertIn("2 PERM", txt)

        tok2, txt2 = format_hq_sidebar_badge(report, permission_count=1, ceo_permission=True)
        self.assertEqual(tok2, "factory_perm")
        self.assertIn("CEO PERM", txt2)

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            lane = ledger.create_lane(
                lane_id="l-1",
                issue_id="i-1",
                repo_root=tmp,
                repo_name="dotfiles",
                worktree_path=tmp,
                branch="feat/i-1",
                base_branch="main",
                base_sha="abc",
                delivery_mode="direct_main",
                delivery_style="direct",
                lane_count=2,
                builder_model="gpt-5",
            )
            lane = ledger.update_lane("l-1", stage="implement", status="NEEDS_USER", failure_category="permission_blocked")
            ltok, ltxt = format_lane_sidebar_badge(lane)
            self.assertEqual(ltok, "factory_perm")
            self.assertIn("PERM:impl", ltxt)

    def test_cli_permissions_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            ledger = FactoryLedger(db_path=db)
            for idx in range(2):
                rec, _ = ledger.open_permission_request(
                    role="build",
                    pane_id=f"p-{idx}",
                    lane_id=f"lane-{idx}",
                    repo_name="dotfiles",
                    stage="implement",
                    tool_kind="command",
                    requested_action="cargo test --workspace",
                    normalized_pattern="command(cargo test)",
                    suggested_rule="command(cargo test)",
                    now=time.time() - 30.0 + idx * 10.0,
                )
                ledger.resolve_permission_requests(request_id=rec.request_id, outcome="approved", now=time.time() - 20.0 + idx * 10.0)

            env = dict(os.environ)
            env["FACTORY_FLEET_ROLE"] = "standalone"
            res = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "permissions", "stats", "--local", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["total_requests"], 2)

            res_ls = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "permissions", "list", "--local", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res_ls.returncode, 0, msg=res_ls.stderr)
            ls_payload = json.loads(res_ls.stdout)
            self.assertEqual(len(ls_payload["permission_requests"]), 2)

    def test_sandbox_bypass_banner_terminates_action_and_dedupes_across_widths(self) -> None:
        narrow = (
            "Requesting permission for:\n"
            "kubectl --context bay get \n"
            "pods,deploy -n news-writer\n"
            " -o wide\n"
            "🔓 Allow sandbox bypass fo\n"
            "r command execution?\n"
            "⚠️ Confirm the command is\n"
            "safe to run outside of the\n"
            " sandbox.\n"
            "❯ 1. Yes\n"
        )
        wide = (
            "Requesting permission for:\n"
            "kubectl --context bay get pods,deploy -n news-writer -o wide\n"
            "🔓 Allow sandbox bypass for command execution?\n"
            "⚠️ Confirm the command is safe to run outside of the sandbox.\n"
            "❯ 1. Yes\n"
        )
        parsed_narrow = parse_permission_prompt(narrow, status_kind="permission")
        parsed_wide = parse_permission_prompt(wide, status_kind="permission")

        self.assertTrue(parsed_narrow["is_physical_permission"])
        self.assertTrue(parsed_narrow["bypass_sandbox"])
        self.assertNotIn("🔓", parsed_narrow["requested_action"])
        self.assertNotIn("Allow sandbox bypass", parsed_narrow["requested_action"])
        self.assertNotIn("Confirm the command", parsed_narrow["requested_action"])
        self.assertEqual(parsed_wide["requested_action"], "kubectl --context bay get pods,deploy -n news-writer -o wide")
        self.assertEqual(parsed_narrow["normalized_pattern"], parsed_wide["normalized_pattern"])

        scrolled_off_header = (
            "docker buildx imagetools inspect docker.butakov.su/library/news-writer-ai:v0.2.133 --raw\n"
            "🔓 Allow sandbox bypass for command execution?\n"
            "⚠️ Confirm the command is safe to run outside of the sandbox.\n"
            "❯ 1. Yes\n"
        )
        parsed_scrolled = parse_permission_prompt(scrolled_off_header)
        self.assertTrue(parsed_scrolled["is_physical_permission"])
        self.assertTrue(parsed_scrolled["bypass_sandbox"])
        self.assertEqual(
            parsed_scrolled["requested_action"],
            "docker buildx imagetools inspect docker.butakov.su/library/news-writer-ai:v0.2.133 --raw",
        )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            rec1, created1 = ledger.open_permission_request(
                role="brain",
                pane_id="t1m6",
                lane_id="kube-lvl47-kube-fcz1y",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind=parsed_narrow["tool_kind"],
                requested_action=parsed_narrow["requested_action"],
                normalized_pattern=parsed_narrow["normalized_pattern"],
                suggested_rule=parsed_narrow["suggested_rule"],
                bypass_sandbox=parsed_narrow["bypass_sandbox"],
                excerpt=parsed_narrow["excerpt"],
            )
            rec2, created2 = ledger.open_permission_request(
                role="brain",
                pane_id="t1m6",
                lane_id="kube-lvl47-kube-fcz1y",
                repo_name="kube-lvl47",
                stage="plan",
                tool_kind=parsed_wide["tool_kind"],
                requested_action=parsed_wide["requested_action"],
                normalized_pattern=parsed_wide["normalized_pattern"],
                suggested_rule=parsed_wide["suggested_rule"],
                bypass_sandbox=parsed_wide["bypass_sandbox"],
                excerpt=parsed_wide["excerpt"],
            )
            self.assertTrue(created1)
            self.assertFalse(created2)
            self.assertEqual(rec1.request_id, rec2.request_id)


class TerminalLanePermissionResolutionTests(unittest.TestCase):
    def _make_controller(self, tmp: Path) -> tuple[FactoryController, FakeBackend, FactoryLedger]:
        ledger = FactoryLedger(db_path=tmp / "state.db")
        backend = FakeBackend()
        herdr = HerdrClient(dry_run=True)
        herdr.dry_run = False
        herdr._backend = backend  # type: ignore[assignment]
        ctrl = FactoryController(ledger=ledger, herdr=herdr, dry_run=False)
        return ctrl, backend, ledger

    def _create_lane(
        self,
        ledger: FactoryLedger,
        tmp: Path,
        lane_id: str,
        *,
        status: str = "RUN",
        workspace_id: str = "ws-1",
    ) -> None:
        ledger.create_lane(
            lane_id=lane_id,
            issue_id=f"issue-{lane_id}",
            repo_root=str(tmp),
            repo_name="dotfiles",
            worktree_path=str(tmp / f"wt-{lane_id}"),
            branch=f"factory/{lane_id}",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=2,
            builder_model="gpt-5",
            workspace_id=workspace_id,
            brain_pane=f"p-brain-{lane_id}",
            build_pane=f"p-build-{lane_id}",
        )
        if status != "RUN":
            ledger.update_lane(lane_id, status=status)

    def test_cleanup_resolves_open_permission_requests_and_preserves_other_lanes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ctrl, backend, ledger = self._make_controller(tmp)
            backend.workspaces = [{"workspace_id": "ws-hq", "label": "factory-hq"}]
            self._create_lane(ledger, tmp, "lane-clean", status="DONE", workspace_id="ws-clean")
            self._create_lane(ledger, tmp, "lane-other", status="RUN", workspace_id="ws-other")

            req_clean, _ = ledger.open_permission_request(
                role="build",
                pane_id="p-build-lane-clean",
                lane_id="lane-clean",
                repo_name="dotfiles",
                stage="implement",
                tool_kind="command",
                requested_action="pytest",
                normalized_pattern="command(pytest)",
                now=100.0,
            )
            req_other, _ = ledger.open_permission_request(
                role="build",
                pane_id="p-build-lane-other",
                lane_id="lane-other",
                repo_name="dotfiles",
                stage="implement",
                tool_kind="command",
                requested_action="ruff",
                normalized_pattern="command(ruff)",
                now=105.0,
            )

            res = ctrl.cleanup("lane-clean")
            self.assertEqual(res["lane_id"], "lane-clean")

            all_reqs = {r.request_id: r for r in ledger.list_permission_requests()}
            cleaned_req = all_reqs[req_clean.request_id]
            self.assertEqual(cleaned_req.status, "resolved")
            self.assertEqual(cleaned_req.outcome, "unknown")
            self.assertIsNotNone(cleaned_req.resolved_at)
            self.assertIsNotNone(cleaned_req.wait_seconds)

            other_req = all_reqs[req_other.request_id]
            self.assertEqual(other_req.status, "open")
            self.assertEqual(other_req.outcome, "open")

            events = ledger.list_events(lane_id="lane-clean")
            self.assertTrue(any(ev.kind == "permission_resolved" for ev in events))

    def test_cancel_lane_resolves_open_permission_requests_and_clears_hq_factory_perm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ctrl, backend, ledger = self._make_controller(tmp)
            backend.workspaces = [
                {"workspace_id": "ws-hq", "label": "factory-hq"},
                {"workspace_id": "ws-cancel", "label": "lane-cancel"},
            ]
            self._create_lane(ledger, tmp, "lane-cancel", status="NEEDS_USER", workspace_id="ws-cancel")
            req, _ = ledger.open_permission_request(
                role="build",
                pane_id="p-build-lane-cancel",
                lane_id="lane-cancel",
                repo_name="dotfiles",
                stage="implement",
                tool_kind="command",
                requested_action="docker ps",
                normalized_pattern="command(docker ps)",
                now=100.0,
            )

            ctrl._publish_sidebar_stats()
            self.assertIn("factory_perm", backend.metadata["ws-hq"]["tokens"])

            updated = ctrl.cancel_lane("lane-cancel", reason="user_cancelled")
            self.assertEqual(updated.status, "CANCELLED")

            all_reqs = {r.request_id: r for r in ledger.list_permission_requests()}
            cancelled_req = all_reqs[req.request_id]
            self.assertEqual(cancelled_req.status, "resolved")
            self.assertEqual(cancelled_req.outcome, "cancelled")
            self.assertIsNotNone(cancelled_req.resolved_at)
            self.assertIsNotNone(cancelled_req.wait_seconds)

            self.assertNotIn("factory_perm", backend.metadata["ws-hq"]["tokens"])
            self.assertIn("factory_perm", backend.metadata["ws-hq"]["clear_tokens"])

    def test_reconcile_stale_permission_requests_direct_and_via_process_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ctrl, backend, ledger = self._make_controller(tmp)
            backend.workspaces = [{"workspace_id": "ws-hq", "label": "factory-hq"}]

            self._create_lane(ledger, tmp, "lane-cleaned", status="CLEANED", workspace_id="ws-1")
            self._create_lane(ledger, tmp, "lane-cancelled", status="CANCELLED", workspace_id="ws-2")
            self._create_lane(ledger, tmp, "lane-run", status="RUN", workspace_id="ws-3")
            self._create_lane(ledger, tmp, "lane-needs-user", status="NEEDS_USER", workspace_id="ws-4")
            self._create_lane(ledger, tmp, "lane-done", status="DONE", workspace_id="ws-5")

            r_cleaned, _ = ledger.open_permission_request(
                role="build", pane_id="p1", lane_id="lane-cleaned",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd1", normalized_pattern="command(cmd1)",
            )
            r_cancelled, _ = ledger.open_permission_request(
                role="build", pane_id="p2", lane_id="lane-cancelled",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd2", normalized_pattern="command(cmd2)",
            )
            r_run, _ = ledger.open_permission_request(
                role="build", pane_id="p3", lane_id="lane-run",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd3", normalized_pattern="command(cmd3)",
            )
            r_needs_user, _ = ledger.open_permission_request(
                role="build", pane_id="p4", lane_id="lane-needs-user",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd4", normalized_pattern="command(cmd4)",
            )
            r_done, _ = ledger.open_permission_request(
                role="build", pane_id="p5", lane_id="lane-done",
                repo_name="dotfiles", stage="deliver", tool_kind="command",
                requested_action="cmd5", normalized_pattern="command(cmd5)",
            )
            r_ceo, _ = ledger.open_permission_request(
                role="ceo", pane_id="p-ceo", lane_id="",
                repo_name="", stage="ceo", tool_kind="command",
                requested_action="cmd6", normalized_pattern="command(cmd6)",
            )

            resolved_count = ctrl.reconcile_stale_permission_requests()
            self.assertEqual(resolved_count, 2)

            by_id = {r.request_id: r for r in ledger.list_permission_requests()}
            self.assertEqual(by_id[r_cleaned.request_id].status, "resolved")
            self.assertEqual(by_id[r_cleaned.request_id].outcome, "unknown")
            self.assertEqual(by_id[r_cancelled.request_id].status, "resolved")
            self.assertEqual(by_id[r_cancelled.request_id].outcome, "cancelled")
            self.assertEqual(by_id[r_run.request_id].status, "open")
            self.assertEqual(by_id[r_needs_user.request_id].status, "open")
            self.assertEqual(by_id[r_done.request_id].status, "open")
            self.assertEqual(by_id[r_ceo.request_id].status, "open")

            # Also verify process_all() invokes reconcile_stale_permission_requests()
            r_cleaned2, _ = ledger.open_permission_request(
                role="brain", pane_id="p1b", lane_id="lane-cleaned",
                repo_name="dotfiles", stage="plan", tool_kind="command",
                requested_action="cmd1b", normalized_pattern="command(cmd1b)",
            )
            ctrl.process_all()
            by_id2 = {r.request_id: r for r in ledger.list_permission_requests()}
            self.assertEqual(by_id2[r_cleaned2.request_id].status, "resolved")
            self.assertEqual(by_id2[r_cleaned2.request_id].outcome, "unknown")

    def test_publish_sidebar_stats_filters_stale_local_and_remote_open_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ctrl, backend, ledger = self._make_controller(tmp)
            backend.workspaces = [{"workspace_id": "ws-hq", "label": "factory-hq"}]

            self._create_lane(ledger, tmp, "lane-cleaned", status="CLEANED", workspace_id="ws-1")
            ledger.open_permission_request(
                role="build", pane_id="p1", lane_id="lane-cleaned",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd1", normalized_pattern="command(cmd1)",
            )

            remote_payload = {
                "machine": "vas-claw",
                "ok": True,
                "collected_at": 1000.0,
                "lanes": [
                    {
                        "lane_id": "lane-remote-cancelled",
                        "issue_id": "iss-rc",
                        "repo_root": "/tmp/r",
                        "repo_name": "dotfiles",
                        "worktree_path": "/tmp/wt-rc",
                        "branch": "factory/rc",
                        "base_branch": "main",
                        "status": "CANCELLED",
                        "stage": "implement",
                    }
                ],
                "permission_requests": [
                    {
                        "request_id": "req-rc",
                        "role": "build",
                        "pane_id": "p-rc",
                        "lane_id": "lane-remote-cancelled",
                        "repo_name": "dotfiles",
                        "stage": "implement",
                        "tool_kind": "command",
                        "requested_action": "cmd-rc",
                        "normalized_pattern": "command(cmd-rc)",
                        "status": "open",
                        "outcome": "open",
                        "requested_at": 900.0,
                    }
                ],
            }
            ctrl._fleet_snapshots = [deserialize_remote_snapshot("vas-claw", remote_payload)]
            ctrl._publish_sidebar_stats()
            self.assertNotIn("factory_perm", backend.metadata["ws-hq"]["tokens"])

    def test_snapshots_exclude_stale_closed_lane_permissions_and_keep_active_and_singleton(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ledger = FactoryLedger(db_path=tmp / "state.db")
            self._create_lane(ledger, tmp, "lane-cleaned", status="CLEANED", workspace_id="ws-1")
            self._create_lane(ledger, tmp, "lane-cancelled", status="CANCELLED", workspace_id="ws-2")
            self._create_lane(ledger, tmp, "lane-active", status="RUN", workspace_id="ws-3")

            ledger.open_permission_request(
                role="build", pane_id="p1", lane_id="lane-cleaned",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd1", normalized_pattern="command(cmd1)",
            )
            ledger.open_permission_request(
                role="build", pane_id="p2", lane_id="lane-cancelled",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd2", normalized_pattern="command(cmd2)",
            )
            r_active, _ = ledger.open_permission_request(
                role="build", pane_id="p3", lane_id="lane-active",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="cmd3", normalized_pattern="command(cmd3)",
            )
            r_ceo, _ = ledger.open_permission_request(
                role="ceo", pane_id="p-ceo", lane_id="",
                repo_name="", stage="ceo", tool_kind="command",
                requested_action="cmd4", normalized_pattern="command(cmd4)",
            )

            # build_hq_snapshot direct filtering
            direct = build_hq_snapshot(
                beads_snapshot={},
                lanes=ledger.list_lanes(active_only=False),
                releases=[],
                events=[],
                alerts=[],
                stats_report=None,
                permission_requests=ledger.list_permission_requests(),
            )
            direct_ids = {row["request_id"] for row in direct["permission_blocks"]}
            self.assertEqual(direct_ids, {r_active.request_id, r_ceo.request_id})

            # collect_hq_snapshot with active_only_lanes=False and active_only_lanes=True
            for active_only in (False, True):
                snap = collect_hq_snapshot(
                    beads_fn=lambda: {},
                    ledger=ledger,
                    active_only_lanes=active_only,
                )
                snap_ids = {row["request_id"] for row in snap["permission_blocks"]}
                self.assertEqual(snap_ids, {r_active.request_id, r_ceo.request_id})

            # build_local_snapshot(..., active_only_lanes=True)
            local_snap = build_local_snapshot(
                ledger=ledger,
                cfg=FleetConfig(),
                active_only_lanes=True,
                agent_statuses={},
            )
            local_perm_ids = {row["request_id"] for row in local_snap["permission_requests"]}
            self.assertEqual(local_perm_ids, {r_active.request_id, r_ceo.request_id})

    def test_factory_ctl_permissions_list_excludes_stale_open_but_keeps_resolved_and_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            db = tmp / "state.db"
            ledger = FactoryLedger(db_path=db)
            self._create_lane(ledger, tmp, "lane-cleaned", status="CLEANED", workspace_id="ws-1")
            self._create_lane(ledger, tmp, "lane-cancelled", status="CANCELLED", workspace_id="ws-2")
            self._create_lane(ledger, tmp, "lane-active", status="RUN", workspace_id="ws-3")

            r_stale_cleaned, _ = ledger.open_permission_request(
                role="build", pane_id="p1", lane_id="lane-cleaned",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="stale1", normalized_pattern="command(stale1)",
            )
            r_resolved_cancelled, _ = ledger.open_permission_request(
                role="build", pane_id="p2", lane_id="lane-cancelled",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="resolved2", normalized_pattern="command(resolved2)",
            )
            ledger.resolve_permission_requests(request_id=r_resolved_cancelled.request_id, outcome="cancelled")
            r_active, _ = ledger.open_permission_request(
                role="build", pane_id="p3", lane_id="lane-active",
                repo_name="dotfiles", stage="implement", tool_kind="command",
                requested_action="active3", normalized_pattern="command(active3)",
            )
            r_ceo, _ = ledger.open_permission_request(
                role="ceo", pane_id="p-ceo", lane_id="",
                repo_name="", stage="ceo", tool_kind="command",
                requested_action="ceo4", normalized_pattern="command(ceo4)",
            )

            env = dict(os.environ)
            env["HOME"] = tmp_str

            res_open = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "permissions", "list", "--local", "--open", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res_open.returncode, 0, msg=res_open.stderr)
            open_ids = {row["request_id"] for row in json.loads(res_open.stdout)["permission_requests"]}
            self.assertEqual(open_ids, {r_active.request_id, r_ceo.request_id})
            self.assertNotIn(r_stale_cleaned.request_id, open_ids)

            res_all = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "permissions", "list", "--local", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res_all.returncode, 0, msg=res_all.stderr)
            all_ids = {row["request_id"] for row in json.loads(res_all.stdout)["permission_requests"]}
            self.assertEqual(all_ids, {r_resolved_cancelled.request_id, r_active.request_id, r_ceo.request_id})
            self.assertNotIn(r_stale_cleaned.request_id, all_ids)


if __name__ == "__main__":
    unittest.main()
