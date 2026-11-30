"""Unit tests and disposable 2-worktree smoke test for Workday Herdr Agent Factory."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_LIB = FACTORY_CFG / "lib"
PROMPTS_DIR = FACTORY_CFG / "prompts"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import (  # noqa: E402
    clear_blocker,
    deliver_push,
    factory_dir,
    freeze_candidate,
    parse_cleanup_verdict,
    parse_review,
    preflight_candidate,
    run_cleanup_audit,
    write_json,
)
from lib.beads import (  # noqa: E402
    BeadDetail,
    BeadIssue,
    _extract_json,
    collect_local_beads,
    discover_local_bead_repos,
    format_updated_date,
    get_bead_detail,
    list_open_beads,
    pick_item,
    render_beads_board,
)
from lib.controller import FactoryController, _make_lane_id  # noqa: E402
from lib.herdr_client import HerdrClient, HerdrError  # noqa: E402
from lib.hq_tui import HqTuiState, _sync_terminal_size, handle_key, render_hq_tui_frame  # noqa: E402
from lib.jev_questions import (  # noqa: E402
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    FactoryJevRouter,
    load_jevgate,
    load_typesafe_api_key,
)
from lib.ledger import EventRecord, FactoryLedger, LaneRecord  # noqa: E402
from lib.repo_policy import copy_worktree_includes, effective_delivery_mode, resolve_repo_policy  # noqa: E402
from lib.stats import build_pipeline_snapshot, compute_stats, parse_since, render_compact_kpis, render_stats  # noqa: E402


class FakeHerdr(HerdrClient):
    """Recording fake Herdr client for offline end-to-end tests."""

    def __init__(self) -> None:
        super().__init__(dry_run=True)
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._seq = 0
        self.workspaces: list[dict[str, Any]] = []
        self.agents: list[dict[str, Any]] = []
        self.panes: dict[str, list[dict[str, Any]]] = {}

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    def workspace_list(self) -> list[dict[str, Any]]:
        return list(self.workspaces)

    def agent_list(self) -> list[dict[str, Any]]:
        return list(self.agents)

    def workspace_create(self, name: str, cwd: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("workspace_create", (name,), {"cwd": cwd, "focus": focus}))
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.workspaces.append({"workspace_id": ws, "label": name})
        self.panes[ws] = [{"pane_id": root_pane}]
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def workspace_focus(self, workspace_id: str) -> dict:
        self.calls.append(("workspace_focus", (workspace_id,), {}))
        return {"ok": True}

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        self.calls.append(("workspace_move", (workspace_id, insert_index), {}))
        return True

    def workspace_close(self, workspace_id: str) -> dict:
        self.calls.append(("workspace_close", (workspace_id,), {}))
        self.workspaces = [w for w in self.workspaces if w.get("workspace_id") != workspace_id]
        self.panes.pop(workspace_id, None)
        return {"ok": True}

    def worktree_create(self, cwd: str, branch: str, base: str | None = None, label: str | None = None, path: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("worktree_create", (cwd, branch), {"base": base, "label": label, "path": path}))
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.panes[ws] = [{"pane_id": root_pane}]
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def worktree_open(self, cwd: str, path: str, branch: str | None = None, label: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("worktree_open", (cwd, path), {"branch": branch, "label": label, "focus": focus}))
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.panes[ws] = [{"pane_id": root_pane}]
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def pane_split(self, pane_id: str, direction: str = "right", cwd: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("pane_split", (pane_id,), {"direction": direction, "cwd": cwd}))
        ws = pane_id.split(":")[0]
        new_pane = f"{ws}:{self._next('p')}"
        self.panes.setdefault(ws, [{"pane_id": f"{ws}:p1"}]).append({"pane_id": new_pane})
        return {"result": {"pane": {"pane_id": new_pane}}}

    def pane_run(self, pane_id: str, command: str) -> dict:
        self.calls.append(("pane_run", (pane_id, command), {}))
        ws = pane_id.split(":")[0]
        for pane in self.panes.get(ws, []):
            if pane.get("pane_id") == pane_id:
                pane["terminal_title"] = command
                pane["terminal_title_stripped"] = command
                break
        return {"ok": True}

    def pane_close(self, pane_id: str) -> dict:
        self.calls.append(("pane_close", (pane_id,), {}))
        ws = pane_id.split(":")[0]
        if ws in self.panes:
            self.panes[ws] = [p for p in self.panes[ws] if p.get("pane_id") != pane_id]
        return {"ok": True}

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        if not workspace_id:
            return []
        if workspace_id in self.panes:
            return [dict(p) for p in self.panes[workspace_id]]
        return [{"pane_id": f"{workspace_id}:p1"}]

    def agent_start(self, name: str, kind: str, pane_id: str, args: list[str] | None = None, timeout_ms: int = 30000) -> dict:
        self.calls.append(("agent_start", (name, kind, pane_id), {"args": args}))
        ws = pane_id.split(":", 1)[0] if ":" in pane_id else "w1"
        self.agents = [a for a in self.agents if a.get("name") != name]
        self.agents.append({"name": name, "pane_id": pane_id, "workspace_id": ws, "agent_status": "idle"})
        return {"ok": True}

    def agent_prompt(self, target: str, text: str, wait: bool = False, timeout_ms: int | None = None) -> dict:
        self.calls.append(("agent_prompt", (target, text), {"wait": wait}))
        return {"ok": True}

    def notification_show(self, title: str, body: str | None = None, **kwargs: Any) -> dict:
        self.calls.append(("notification_show", (title,), {"body": body, **kwargs}))
        return {"ok": True}


def _make_stub_jev(probs_by_key: dict[str, float | None]):
    jg = load_jevgate()

    def fake_post(url: str, body: dict[str, Any], api_key: str, timeout_s: float) -> Any:
        answers: dict[str, dict[str, Any]] = {}
        for key in body.get("questions", {}):
            p = probs_by_key.get(key)
            if p is None:
                raise jg.JevTransportError("timeout")
            answers[key] = {"noul": p}
        return {"model_version": "jev-1.13.0", "usage": {"input_tokens": 100}, "answers": answers}

    sink = jg.ListSink()
    jev = jg.Jev("test-key", model=jg.DEFAULT_MODEL, post=fake_post, sink=sink)
    return jev, sink


class TestVendoredJevgatePin(unittest.TestCase):
    def test_pin_matches(self) -> None:
        pinned = (FACTORY_LIB / "jevgate_single.sha256").read_text(encoding="utf-8").split()[0]
        actual = hashlib.sha256((FACTORY_LIB / "jevgate_single.py").read_bytes()).hexdigest()
        self.assertEqual(actual, pinned, "jevgate_single.py was edited by hand; re-vendor instead")


class TestRolePrompts(unittest.TestCase):
    def test_prompts_concise_and_v1_clean(self) -> None:
        for name in ("ceo.md", "orchestrator.md", "brain.md", "builder.md"):
            path = PROMPTS_DIR / name
            self.assertTrue(path.exists(), f"Missing prompt: {name}")
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertLess(len(lines), 80, f"{name} exceeds 80-line anti-bloat cap ({len(lines)} lines)")
            lower = text.lower()
            self.assertIn("invoke_subagent", lower, f"{name} should document subagent delegation")
            self.assertIn("flash", lower, f"{name} should specify flash/flash_lite subagent tiering")
            for forbidden in ("codex", "opencode", "deepseek"):
                self.assertNotIn(forbidden, lower, f"{name} should not mention {forbidden} in v1")
        ceo_text = (PROMPTS_DIR / "ceo.md").read_text(encoding="utf-8").lower()
        self.assertIn("never spawn write-capable subagents", ceo_text)
        brain_text = (PROMPTS_DIR / "brain.md").read_text(encoding="utf-8").lower()
        self.assertIn("closeout.json", brain_text)
        builder_text = (PROMPTS_DIR / "builder.md").read_text(encoding="utf-8").lower()
        self.assertIn("delivery.json", builder_text)


class TestJevFiveGates(unittest.TestCase):
    def test_shadow_mode_keeps_incumbent_and_logs(self) -> None:
        jev, sink = _make_stub_jev({
            "is_mechanical_edit": 0.95,
            "needs_multi_slice_orchestration": 0.05,
            "touches_high_risk_area": 0.05,
        })
        router = FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"intake": False})
        res = router.gate1_intake(issue_id="t-1", title="Rename constant", body="", repo_name="demo", computed={})
        self.assertFalse(res.active)
        self.assertEqual(res.decision["builder_model"], MODEL_BUILDER_DEFAULT)
        self.assertEqual(res.candidate["builder_model"], MODEL_BUILDER_FAST)
        self.assertTrue(any(r.get("kind") == "shadow" for r in sink.rows))

    def test_gate1_active_mechanical_vs_complex_vs_unsure(self) -> None:
        jev_fast, sink = _make_stub_jev({
            "is_mechanical_edit": 0.92,
            "needs_multi_slice_orchestration": 0.05,
            "touches_high_risk_area": 0.05,
        })
        r1 = FactoryJevRouter(jev_client=jev_fast, sink=sink, active_gates={"intake": True}).gate1_intake(
            issue_id="t-1", title="Fix typo", body="", repo_name="demo", computed={}
        )
        self.assertEqual(r1.decision["lanes"], 2)
        self.assertEqual(r1.decision["builder_model"], MODEL_BUILDER_FAST)

        jev_fail, sink2 = _make_stub_jev({})
        r2 = FactoryJevRouter(jev_client=jev_fail, sink=sink2, active_gates={"intake": True}).gate1_intake(
            issue_id="t-2", title="Auth refactor", body="", repo_name="demo", computed={}
        )
        self.assertEqual(r2.decision["lanes"], 3)
        self.assertEqual(r2.decision["builder_model"], MODEL_BUILDER_DEFAULT)

    def test_gate2_watchdog_progress_vs_loop_vs_limit(self) -> None:
        jev, sink = _make_stub_jev({"is_making_progress": 0.9, "is_repeating_same_failure": 0.05})
        router = FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"watchdog": True})
        res = router.gate2_watchdog(
            lane_id="l1", window_ms=300000, output_events=5, file_changes=2,
            repeat_error_count=0, last_progress_ms_ago=10000, extensions_used=0,
        )
        self.assertEqual(res.decision["action"], "extend")

        res_cap = router.gate2_watchdog(
            lane_id="l1", window_ms=300000, output_events=5, file_changes=2,
            repeat_error_count=0, last_progress_ms_ago=10000, extensions_used=2,
        )
        self.assertEqual(res_cap.decision["action"], "escalate")

    def test_gate3_escalation_routes_human_and_ceo(self) -> None:
        jev_user, sink = _make_stub_jev({
            "is_recoverable_in_lane": 0.1,
            "is_cross_task_or_arch_blocker": 0.2,
            "needs_human_product_decision": 0.92,
            "requests_privileged_or_destructive_action": 0.1,
        })
        r = FactoryJevRouter(jev_client=jev_user, sink=sink, active_gates={"escalation": True}).gate3_escalation(
            lane_id="l1", lanes=3, blocker={"failure": "ambiguous pricing"}, recent_output="",
        )
        self.assertEqual(r.decision["target"], "user")
        self.assertTrue(r.decision["notify_user"])

    def test_gate4_diff_risk_triggers_adversarial_on_high_risk_or_unsure(self) -> None:
        jev_low, sink = _make_stub_jev({
            "changes_auth_or_access": 0.05,
            "changes_public_behavior": 0.1,
            "touches_persisted_data": 0.05,
            "changes_deployment_or_config": 0.05,
            "matches_stated_issue": 0.92,
            "needs_new_tests": 0.1,
        })
        low = FactoryJevRouter(jev_client=jev_low, sink=sink, active_gates={"diff_risk": True}).gate4_diff_risk(
            lane_id="l1", candidate_sha="a" * 64, issue={}, diff_text="", changed_paths=[], computed={},
        )
        self.assertFalse(low.decision["needs_adversarial_review"])

        jev_auth, sink2 = _make_stub_jev({
            "changes_auth_or_access": 0.91,
            "changes_public_behavior": 0.1,
            "touches_persisted_data": 0.05,
            "changes_deployment_or_config": 0.05,
            "matches_stated_issue": 0.92,
            "needs_new_tests": 0.8,
        })
        high = FactoryJevRouter(jev_client=jev_auth, sink=sink2, active_gates={"diff_risk": True}).gate4_diff_risk(
            lane_id="l1", candidate_sha="a" * 64, issue={}, diff_text="", changed_paths=[], computed={},
        )
        self.assertTrue(high.decision["needs_adversarial_review"])

    def test_gate5_ci_flake_retry_vs_regression(self) -> None:
        jev_flake, sink = _make_stub_jev({
            "is_transient_flake_or_infra": 0.9,
            "is_regression_from_diff": 0.05,
            "is_missing_env_or_permission": 0.05,
        })
        r = FactoryJevRouter(jev_client=jev_flake, sink=sink, active_gates={"ci_failure": True}).gate5_ci_failure(
            lane_id="l1", job_name="test", exit_code=1, failure_summary="ETIMEDOUT", changed_paths=[], retries_used=0,
        )
        self.assertEqual(r.decision["action"], "retry_ci")

    def test_gate6_cleanup_ready_approve_hold_and_unsure(self) -> None:
        self.assertEqual(parse_cleanup_verdict("CLEANUP_VERDICT: APPROVE\nREASON: ok"), "APPROVE")
        self.assertEqual(parse_cleanup_verdict("CLEANUP_VERDICT: HOLD\nREASON: dirty"), "HOLD")
        self.assertEqual(parse_cleanup_verdict("ambiguous text"), "HOLD")

        jev_ok, sink = _make_stub_jev({
            "is_delivery_verified_on_remote": 0.92,
            "is_closeout_and_bead_complete": 0.90,
            "has_uncommitted_or_unmerged_work_at_risk": 0.05,
        })
        r_ok = FactoryJevRouter(jev_client=jev_ok, sink=sink, active_gates={"cleanup_ready": True}).gate6_cleanup_ready(
            lane_id="l1",
            delivery_mode="deliver",
            hq_approved=True,
            bead_closed=True,
            delivery={"status": "delivered", "remote_verified": True},
            closeout={"status": "done"},
            dirty_files=[],
            wiki_lock_held_by_lane=False,
        )
        self.assertEqual(r_ok.decision["action"], "approve")

        r_local = FactoryJevRouter(jev_client=jev_ok, sink=sink, active_gates={"cleanup_ready": True}).gate6_cleanup_ready(
            lane_id="l1",
            delivery_mode="local-only",
            hq_approved=True,
            bead_closed=True,
            delivery={"status": "delivered", "remote_verified": True},
            closeout={"status": "done"},
            dirty_files=[],
            wiki_lock_held_by_lane=False,
        )
        self.assertEqual(r_local.decision["action"], "hold")

        jev_unsure, sink2 = _make_stub_jev({})
        r_unsure = FactoryJevRouter(jev_client=jev_unsure, sink=sink2, active_gates={"cleanup_ready": True}).gate6_cleanup_ready(
            lane_id="l1",
            delivery_mode="deliver",
            hq_approved=True,
            bead_closed=True,
            delivery={"status": "delivered", "remote_verified": True},
            closeout={"status": "done"},
            dirty_files=[],
            wiki_lock_held_by_lane=False,
        )
        self.assertEqual(r_unsure.decision["action"], "hold")

    def test_private_env_file_loader_enforces_0600_without_mutating_env(self) -> None:
        old = os.environ.pop("TYPESAFE_API_KEY", None)
        try:
            with tempfile.TemporaryDirectory() as td:
                env_file = Path(td) / ".env"
                env_file.write_text('TYPESAFE_API_KEY="ts_test_123"\n', encoding="utf-8")
                os.chmod(env_file, 0o644)
                self.assertEqual(load_typesafe_api_key(env_file), "")
                os.chmod(env_file, 0o600)
                self.assertEqual(load_typesafe_api_key(env_file), "ts_test_123")
                self.assertNotIn("TYPESAFE_API_KEY", os.environ)
        finally:
            if old is not None:
                os.environ["TYPESAFE_API_KEY"] = old


class TestRepoPolicyAndWorktreeInclude(unittest.TestCase):
    def test_dotfiles_policy_detected(self) -> None:
        pol = resolve_repo_policy(WORKTREE_ROOT)
        self.assertEqual(pol.delivery_style, "local_squash_no_ci")
        self.assertFalse(pol.has_ci)
        self.assertIn("python3 validate.py", pol.validation_commands)
        self.assertNotIn("python3 -m unittest", pol.validation_commands)
        self.assertEqual(effective_delivery_mode(pol, "auto"), "deliver")
        self.assertEqual(effective_delivery_mode(pol, "pr"), "pr")

    def test_validation_commands_requires_tests_init(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "pyproj"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
            (repo / "tests").mkdir()
            self.assertNotIn("python3 -m unittest", resolve_repo_policy(repo).validation_commands)
            (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
            self.assertIn("python3 -m unittest", resolve_repo_policy(repo).validation_commands)

    def test_worktree_include_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            src.mkdir()
            dst.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(src), check=True, capture_output=True)
            (src / ".gitignore").write_text(".env.local\n", encoding="utf-8")
            (src / ".env.local").write_text("FOO=bar\n", encoding="utf-8")
            (Path(td) / "outside.txt").write_text("secret\n", encoding="utf-8")
            copied = copy_worktree_includes(src, dst, [".env.local", "../outside.txt"])
            self.assertEqual(copied, [".env.local"])
            self.assertTrue((dst / ".env.local").exists())
            self.assertFalse((dst / "outside.txt").exists())

    def test_workflow_trigger_distinguishes_push_only_from_pr_ci(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "wfproj"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "master"], cwd=str(repo), check=True, capture_output=True)
            wf_dir = repo / ".forgejo" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "release.yml").write_text(
                "name: release\non:\n  push:\n    branches: [master]\n    tags: ['v*']\n  workflow_dispatch:\n# not pull_request\n",
                encoding="utf-8",
            )
            pol_push = resolve_repo_policy(repo)
            self.assertTrue(pol_push.has_ci)
            self.assertEqual(pol_push.delivery_style, "local_squash")

            (wf_dir / "ci.yml").write_text(
                "name: ci\non:\n  pull_request:\n    branches: [master]\n",
                encoding="utf-8",
            )
            pol_pr = resolve_repo_policy(repo)
            self.assertTrue(pol_pr.has_ci)
            self.assertEqual(pol_pr.delivery_style, "pr_ci")


class TestDisposableTwoWorktreeSmoke(unittest.TestCase):
    def _init_disposable_repo(self, root: Path) -> None:
        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True)

        root.mkdir(parents=True, exist_ok=True)
        git("init", "-b", "main")
        git("config", "user.name", "linroot")
        git("config", "user.email", "nevalions@gmail.com")
        (root / "AGENTS.md").write_text("This repo has no CI, intentionally.\n", encoding="utf-8")
        (root / ".gitignore").write_text(".env.local\n.factory/\n", encoding="utf-8")
        (root / ".worktreeinclude").write_text(".env.local\n", encoding="utf-8")
        (root / ".env.local").write_text("DEV_PORT=0\n", encoding="utf-8")
        (root / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        git("add", "AGENTS.md", ".gitignore", ".worktreeinclude", "app.py")
        git("commit", "-m", "chore: initial commit")

    def test_parallel_lanes_blocker_ceo_wiki_lock_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-smoke-") as td:
            base = Path(td)
            repo = base / "demo-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)

            jev, sink = _make_stub_jev({
                "is_mechanical_edit": 0.9,
                "needs_multi_slice_orchestration": 0.05,
                "touches_high_risk_area": 0.05,
                "changes_auth_or_access": 0.92,
                "changes_public_behavior": 0.1,
                "touches_persisted_data": 0.05,
                "changes_deployment_or_config": 0.05,
                "matches_stated_issue": 0.9,
                "needs_new_tests": 0.1,
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.9,
                "needs_human_product_decision": 0.1,
                "requests_privileged_or_destructive_action": 0.1,
            })
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            router = FactoryJevRouter(
                jev_client=jev,
                sink=sink,
                active_gates={"intake": True, "watchdog": True, "escalation": True, "diff_risk": True, "ci_failure": True},
            )
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=router,
                prompts_dir=PROMPTS_DIR,
                max_lanes=2,
                dry_run=True,
            )

            ctl.up(hq_cwd=base / "hq")
            lane1 = ctl.spawn(repo, "demo-1", title="Fix greet", worktree_base_dir=wt_dir)
            lane2 = ctl.spawn(repo, "demo-2", title="Add docs", worktree_base_dir=wt_dir)

            self.assertEqual(lane1.builder_model, MODEL_BUILDER_FAST)
            self.assertTrue((Path(lane1.worktree_path) / ".env.local").exists())
            self.assertTrue((Path(lane2.worktree_path) / ".env.local").exists())

            with self.assertRaises(RuntimeError):
                ctl.spawn(repo, "demo-3", title="Over cap", worktree_base_dir=wt_dir)

            write_json(factory_dir(lane1.worktree_path) / "blocker.json", {
                "goal": "demo-1",
                "stage": "plan",
                "failure": "ambiguous_contract",
                "recommended": "clarify return type",
                "needs_human": False,
            })
            ctl.process_all()
            l1 = ledger.get_lane(lane1.lane_id)
            l2 = ledger.get_lane(lane2.lane_id)
            self.assertEqual(l1.status, "NEEDS_CEO")
            self.assertEqual(l1.ceo_wakes, 1)
            self.assertEqual(l2.status, "RUN")

            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane1.lane_id).ceo_wakes, 1)

            fdir2 = factory_dir(lane2.worktree_path)
            (fdir2 / "plan.md").write_text("# Plan\nAdd README.md\n", encoding="utf-8")
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane2.lane_id).stage, "implement")

            (Path(lane2.worktree_path) / "README.md").write_text("# Demo\n", encoding="utf-8")
            write_json(fdir2 / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}], "summary": "Added README"})
            ctl.process_all()
            l2 = ledger.get_lane(lane2.lane_id)
            self.assertEqual(l2.stage, "review")
            self.assertTrue((fdir2 / "adversarial.md").exists())

            (fdir2 / "review.md").write_text(
                f"candidate_sha256: {l2.last_candidate_sha}\nVERDICT: FIX\n- [KEY-1] Add usage line\n",
                encoding="utf-8",
            )
            ctl.process_all()
            l2 = ledger.get_lane(lane2.lane_id)
            self.assertEqual(l2.stage, "implement")
            self.assertEqual(l2.repair_rounds, 1)

            (Path(lane2.worktree_path) / "README.md").write_text("# Demo\n\nUsage: python3 app.py\n", encoding="utf-8")
            write_json(fdir2 / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}], "summary": "Added usage"})
            ctl.process_all()
            l2 = ledger.get_lane(lane2.lane_id)
            self.assertEqual(l2.stage, "review")
            (fdir2 / "review.md").write_text(f"candidate_sha256: {l2.last_candidate_sha}\nVERDICT: PASS\n", encoding="utf-8")
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane2.lane_id).stage, "deliver")

            ok, _ = ledger.acquire_lock("wiki", lane1.lane_id)
            self.assertTrue(ok)
            write_json(fdir2 / "delivery.json", {"status": "delivered"})
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane2.lane_id).status, "WAIT_WIKI_LOCK")

            ledger.release_lock("wiki", lane1.lane_id)
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane2.lane_id).stage, "closeout")

            write_json(fdir2 / "closeout.json", {"status": "done", "honcho": "ok", "wiki": "ok"})
            ctl.process_all()
            l2 = ledger.get_lane(lane2.lane_id)
            self.assertEqual(l2.status, "DONE")
            self.assertIsNone(ledger.lock_status("wiki"))

            with self.assertRaises(RuntimeError):
                ctl.cleanup(lane2.lane_id)

            subprocess.run(["git", "add", "README.md"], cwd=lane2.worktree_path, check=True)
            subprocess.run(["git", "commit", "-m", "docs: add readme"], cwd=lane2.worktree_path, check=True, capture_output=True)
            src_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=lane2.worktree_path, check=True, capture_output=True, text=True).stdout.strip()
            cleaned = ctl.cleanup(lane2.lane_id, expected_source_sha=src_sha)
            self.assertTrue(cleaned["worktree_removed"])
            self.assertTrue(cleaned["branch_deleted"])
            self.assertFalse(Path(lane2.worktree_path).exists())
            self.assertEqual(ledger.get_lane(lane2.lane_id).status, "CLEANED")

            board = ctl.render_board()
            self.assertIn("WORKDAY AGENT FACTORY", board)
            self.assertIn(lane1.lane_id, board)

    def test_repair_cap_enforced_per_finding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-cap-") as td:
            base = Path(td)
            repo = base / "cap-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            lane = ctl.spawn(repo, "cap-1", title="Fix bug", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)
            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()
            for idx in range(3):
                (Path(lane.worktree_path) / "app.py").write_text(f"def greet():\n    return 'v{idx}'\n", encoding="utf-8")
                write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
                ctl.process_all()
                cur = ledger.get_lane(lane.lane_id)
                (fdir / "review.md").write_text(
                    f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: FIX\n- [KEY-1] Still broken\n",
                    encoding="utf-8",
                )
                ctl.process_all()
            final = ledger.get_lane(lane.lane_id)
            self.assertEqual(final.status, "NEEDS_CEO")
            self.assertEqual(final.repair_rounds, 3)
            self.assertEqual(final.ceo_wakes, 1)
            self.assertTrue((fdir / "blocker.json").exists())

    def test_beads_sort_order_and_picker_and_resume(self) -> None:
        raw = 'WARN[0000] dolt warning\n[{"id":"b-1","title":"Old"}]\nNOTE: trailing line\n'
        parsed = _extract_json(raw)
        self.assertEqual(parsed, [{"id": "b-1", "title": "Old"}])

        issues = [
            BeadIssue(id="b-old", title="Older", status="open", priority=1, updated_at="2026-11-28T10:00:00Z"),
            BeadIssue(id="b-new", title="Newest", status="in_progress", priority=2, updated_at="2026-11-29T15:00:00Z"),
            BeadIssue(id="b-mid", title="Middle", status="open", priority=0, updated_at="2026-11-29T12:00:00Z"),
        ]
        ordered = [i.id for i in sorted(issues, key=lambda b: b.sort_key())]
        self.assertEqual(ordered, ["b-new", "b-mid", "b-old"])

        from unittest.mock import patch
        items = [("__new__", "[+] Create new bead"), ("b-new", "Newest"), ("b-mid", "Middle")]
        with patch("builtins.input", return_value="0"):
            self.assertEqual(pick_item(items, use_fzf=False), "__new__")
        with patch("builtins.input", return_value="1"):
            self.assertEqual(pick_item(items, use_fzf=False), "b-new")
        with patch("builtins.input", return_value="q"):
            self.assertIsNone(pick_item(items, use_fzf=False))

        with tempfile.TemporaryDirectory(prefix="factory-resume-") as td:
            base = Path(td)
            repo = base / "resume-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            lane = ctl.spawn(repo, "res-1", title="Resume me", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)
            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "implement")

            herdr.calls.clear()
            resumed = ctl.resume("res-1", repo_path=repo)
            self.assertEqual(resumed["action"], "resumed_lane")
            self.assertTrue(resumed["reopened"])
            self.assertTrue(any(c[0] == "worktree_open" for c in herdr.calls))
            prompts = [c[1] for c in herdr.calls if c[0] == "agent_prompt"]
            self.assertTrue(any("plan.md implement" in text for _, text in prompts))

            pre_wt = wt_dir / "manual-res-2"
            subprocess.run(["git", "worktree", "add", str(pre_wt), "-b", "factory/res-2", "main"], cwd=str(repo), check=True, capture_output=True)
            adopted = ctl.resume("res-2", repo_path=repo, worktree_base_dir=wt_dir)
            self.assertEqual(adopted["action"], "adopted_worktree")
            self.assertEqual(Path(adopted["lane"]["worktree_path"]).resolve(), pre_wt.resolve())

    def test_lane_id_dedup_worktree_open_flags_and_startup_blocked(self) -> None:
        self.assertEqual(_make_lane_id("dotfiles", "dotfiles-x1g"), "dotfiles-x1g")
        self.assertEqual(_make_lane_id("jevgate", "issue-7"), "jevgate-issue-7")

        captured_cmds: list[list[str]] = []

        class RecordingHerdr(HerdrClient):
            def _run(self, args: list[str], timeout: float = 30.0) -> dict[str, Any]:
                captured_cmds.append(list(args))
                return {"result": {"workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "w1:p1"}}}

        rec = RecordingHerdr(dry_run=False)
        rec.worktree_open(cwd="/tmp/repo", path="/tmp/wt", branch="factory/x", label="x")
        self.assertIn("--path", captured_cmds[0])
        self.assertNotIn("--branch", captured_cmds[0])
        self.assertIn("--trust-repository", captured_cmds[0])

        class BlockedStartHerdr(FakeHerdr):
            def agent_start(self, name: str, kind: str, pane_id: str, args: list[str] | None = None, timeout_ms: int = 30000) -> dict:
                raise HerdrError(
                    'agent_not_ready: blocked during startup',
                    returncode=1,
                    stderr='{"error":{"code":"agent_not_ready","message":"blocked during startup"}}',
                )

        with tempfile.TemporaryDirectory(prefix="factory-blocked-") as td:
            base = Path(td)
            repo = base / "dotfiles"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=BlockedStartHerdr(),
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            lane = ctl.spawn(repo, "dotfiles-x1g", title="Test startup block", worktree_base_dir=wt_dir)
            self.assertEqual(lane.lane_id, "dotfiles-x1g")
            self.assertEqual(lane.status, "NEEDS_USER")
            self.assertIn("Startup prompt", lane.blocker_summary or "")

    def test_auto_mode_and_intake_wait_does_not_wake_ceo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-intake-") as td:
            base = Path(td)
            repo = base / "intake-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            up_res = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(up_res["action"], "started")
            self.assertTrue(up_res["pinned_top"])
            self.assertIn(("workspace_move", (up_res["workspace_id"], 0), {}), herdr.calls)
            pane_runs = [c[1] for c in herdr.calls if c[0] == "pane_run"]
            self.assertTrue(
                any(pid == up_res["board_pane"] and "factory-ctl" in cmd and "watch" in cmd and "beads-watch" not in cmd for pid, cmd in pane_runs),
                f"Expected factory-ctl watch in board pane, got {pane_runs}",
            )
            self.assertTrue(up_res.get("beads_pane"))
            self.assertIn(
                ("pane_split", (up_res["board_pane"],), {"direction": "down", "cwd": str((base / "hq").resolve())}),
                herdr.calls,
            )
            self.assertTrue(
                any(pid == up_res["beads_pane"] and "factory-ctl" in cmd and "beads-watch" in cmd for pid, cmd in pane_runs),
                f"Expected factory-ctl beads-watch in beads pane, got {pane_runs}",
            )
            split_count_after_start = sum(1 for c in herdr.calls if c[0] == "pane_split")
            second_up = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(second_up["action"], "already_running")
            self.assertEqual(second_up["workspace_id"], up_res["workspace_id"])
            self.assertEqual(sum(1 for c in herdr.calls if c[0] == "workspace_create"), 1)
            self.assertEqual(sum(1 for c in herdr.calls if c[0] == "pane_split"), split_count_after_start)
            self.assertIn(("workspace_focus", (up_res["workspace_id"],), {}), herdr.calls)
            lane = ctl.spawn(repo, "in-1", title="temp title", lanes_opt="3", worktree_base_dir=wt_dir)
            starts = {c[1][0]: c[2]["args"] for c in herdr.calls if c[0] == "agent_start"}
            self.assertIn("auto", starts["ceo"])
            self.assertIn("--settings", starts["ceo"])
            ceo_cfg = json.loads(Path(up_res["ceo_settings"]).read_text(encoding="utf-8"))
            self.assertIn("write_file(*)", ceo_cfg["permissions"]["deny"])
            self.assertIn("command(herdr agent prompt)", ceo_cfg["permissions"]["allow"])
            self.assertIn("command(herdr notification show)", ceo_cfg["permissions"]["allow"])
            self.assertIn(str((base / "hq").resolve()), ceo_cfg["trustedWorkspaces"])
            for role in ("orch", "brain", "build"):
                key = f"{role}-{lane.lane_id}"
                self.assertIn("auto", starts[key], f"{key} should launch in --mode auto")
                self.assertIn("--settings", starts[key], f"{key} should pass --settings with trustedWorkspaces")
            lane_cfg = json.loads((factory_dir(lane.worktree_path) / "pane-settings.json").read_text(encoding="utf-8"))
            self.assertIn(str(Path(lane.worktree_path).resolve()), lane_cfg["trustedWorkspaces"])
            prompts = [c[1] for c in herdr.calls if c[0] == "agent_prompt"]
            self.assertTrue(any("task.json intake" in text for _, text in prompts))

            updated = ctl.process_lane(lane, agent_statuses={lane.orch_pane: "blocked"})
            self.assertEqual(updated.status, "AWAIT_INTAKE")
            self.assertEqual(updated.ceo_wakes, 0)

    def test_permissions_template_preflight_clear_blocker_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-rot-") as td:
            base = Path(td)
            repo = base / "dotfiles"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            (repo / ".beads").mkdir()
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            up_res = ctl.up(hq_cwd=base / "hq")
            ceo_cfg = json.loads(Path(up_res["ceo_settings"]).read_text(encoding="utf-8"))
            self.assertIn("write_file(*)", ceo_cfg["permissions"]["deny"])
            self.assertIn("command(factory-ctl preflight)", ceo_cfg["permissions"]["allow"])

            lane = ctl.spawn(repo, "rot-1", title="Rotation test", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)
            lane_cfg = json.loads((fdir / "pane-settings.json").read_text(encoding="utf-8"))
            repo_git = str((repo / ".git").resolve())
            repo_beads = str((repo / ".beads").resolve())
            self.assertIn(repo_git, lane_cfg["trustedWorkspaces"])
            self.assertIn(repo_beads, lane_cfg["trustedWorkspaces"])
            self.assertNotIn(str(repo.resolve()), lane_cfg["trustedWorkspaces"])
            spawn_starts = {c[1][0]: c[2]["args"] for c in herdr.calls if c[0] == "agent_start"}
            for role in ("brain", "build"):
                rargs = spawn_starts[f"{role}-{lane.lane_id}"]
                self.assertIn("--add-dir", rargs)
                self.assertIn(repo_git, rargs)
                self.assertIn(repo_beads, rargs)
                self.assertNotIn(str(repo.resolve()), rargs)
            self.assertIn(f"write_file({fdir})", lane_cfg["permissions"]["allow"])
            self.assertIn("command(factory-ctl)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(factory/.local/bin/factory-ctl)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(stylua)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(git worktree remove)", lane_cfg["permissions"]["deny"])

            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()

            orig_build = ledger.get_lane(lane.lane_id).build_pane
            orig_brain = ledger.get_lane(lane.lane_id).brain_pane
            splits_before_rot = len([c for c in herdr.calls if c[0] == "pane_split"])

            for idx in range(1, 4):
                (Path(lane.worktree_path) / "app.py").write_text(f"def greet():\n    return 'r{idx}'\n", encoding="utf-8")
                write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
                ctl.process_all()
                pf = json.loads((fdir / "preflight.json").read_text(encoding="utf-8"))
                self.assertTrue(pf["sha_consistent"])
                self.assertTrue(pf["all_checks_passed"])
                self.assertTrue(pf["ready_for_review"])
                self.assertTrue(pf["merge_clean"])

                cur = ledger.get_lane(lane.lane_id)
                (fdir / "review.md").write_text(
                    f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: FIX\n- [KEY-{idx}] Fix item {idx}\n",
                    encoding="utf-8",
                )
                ctl.process_all()

            after_rot = ledger.get_lane(lane.lane_id)
            self.assertEqual(after_rot.repair_rounds, 3)
            self.assertNotEqual(after_rot.build_pane, orig_build)
            self.assertNotEqual(after_rot.brain_pane, orig_brain)
            closed_panes = [c[1][0] for c in herdr.calls if c[0] == "pane_close"]
            self.assertIn(orig_build, closed_panes)
            self.assertIn(orig_brain, closed_panes)
            rot_split_targets = [c[1][0] for c in herdr.calls if c[0] == "pane_split"][splits_before_rot:]
            self.assertEqual(rot_split_targets, [orig_brain, orig_build])
            rot_starts = [c for c in herdr.calls if c[0] == "agent_start"][-2:]
            for _, _, kwargs in rot_starts:
                self.assertIn(repo_git, kwargs["args"])
                self.assertIn(repo_beads, kwargs["args"])
                self.assertNotIn(str(repo.resolve()), kwargs["args"])

            write_json(fdir / "blocker.json", {"failure": "temp"})
            pf_blocked = preflight_candidate(lane.worktree_path, write_artifact=False)
            self.assertTrue(pf_blocked["has_blocker"])
            self.assertFalse(pf_blocked["ready_for_review"])
            cleared = clear_blocker(lane.worktree_path)
            self.assertTrue(cleared["removed"])
            self.assertFalse((fdir / "blocker.json").exists())
            self.assertFalse(clear_blocker(lane.worktree_path)["removed"])

    def test_deliver_push_gates_and_squash_and_branch_push(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-deliver-") as td:
            base = Path(td)
            origin = base / "origin.git"
            repo = base / "demo"
            wt_dir = base / "worktrees"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
            self._init_disposable_repo(repo)
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)

            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            lane = ctl.spawn(repo, "dp-1", title="Add greeting", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)

            (wt / "app.py").write_text("def greet():\n    return 'hands-free'\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: hands-free"], cwd=str(wt), check=True, capture_output=True)
            frozen = freeze_candidate(wt, lane.base_sha, checks=[{"command": "true", "exit_code": 0}])
            cand_sha = frozen["candidate_sha256"]

            with self.assertRaisesRegex(RuntimeError, "expected 'PASS'"):
                deliver_push(wt, squash=True)

            (fdir / "review.md").write_text(f"candidate_sha256: {'0' * 64}\nVERDICT: PASS\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "SHA"):
                deliver_push(wt, squash=True)

            (fdir / "review.md").write_text(f"candidate_sha256: {cand_sha}\nVERDICT: PASS\n", encoding="utf-8")
            write_json(fdir / "blocker.json", {"failure": "hold"})
            with self.assertRaisesRegex(RuntimeError, "blocker.json"):
                deliver_push(wt, squash=True)
            clear_blocker(wt)

            res = deliver_push(wt, squash=True, commit_message="feat: hands-free delivery")
            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["branch"], "main")
            self.assertTrue(res["remote_verified"])
            self.assertEqual(res["candidate_sha256"], cand_sha)
            remote_main = subprocess.check_output(
                ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/main"], text=True
            ).strip()
            self.assertEqual(remote_main, res["commit_sha"])
            delivery_doc = json.loads((fdir / "delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(delivery_doc["status"], "delivered")

            lane2 = ctl.spawn(repo, "dp-2", title="PR branch", requested_mode="pr", worktree_base_dir=wt_dir)
            wt2 = Path(lane2.worktree_path)
            fdir2 = factory_dir(wt2)
            (wt2 / "README.md").write_text("# PR\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(wt2), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "docs: pr"], cwd=str(wt2), check=True, capture_output=True)
            frozen2 = freeze_candidate(wt2, lane2.base_sha, checks=[{"command": "true", "exit_code": 0}])
            (fdir2 / "review.md").write_text(
                f"candidate_sha256: {frozen2['candidate_sha256']}\nVERDICT: PASS\n", encoding="utf-8"
            )
            res2 = deliver_push(wt2)
            self.assertEqual(res2["status"], "delivered")
            self.assertEqual(res2["branch"], lane2.branch)
            self.assertTrue(res2["remote_verified"])

            lane3 = ctl.spawn(repo, "dp-3", title="Local only", requested_mode="local-only", worktree_base_dir=wt_dir)
            with self.assertRaisesRegex(RuntimeError, "delivery_mode"):
                deliver_push(lane3.worktree_path)

    def test_working_guard_prevents_stale_review_blocker_and_clears_summary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-guard-") as td:
            base = Path(td)
            repo = base / "guard-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            lane = ctl.spawn(repo, "gd-1", title="Race guard", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)
            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()

            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'new'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            cur = ledger.get_lane(lane.lane_id)
            still_impl = ctl.process_lane(cur, agent_statuses={cur.build_pane: "working"})
            self.assertEqual(still_impl.stage, "implement")

            ctl.process_all()
            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "review")
            ledger.update_lane(lane.lane_id, blocker_summary="brain_review_blocked")
            cur = ledger.get_lane(lane.lane_id)

            (fdir / "review.md").write_text(
                f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: BLOCKED\n", encoding="utf-8"
            )
            during_recheck = ctl.process_lane(cur, agent_statuses={cur.brain_pane: "working"})
            self.assertEqual(during_recheck.stage, "review")
            self.assertFalse((fdir / "blocker.json").exists())

            (fdir / "review.md").write_text(
                f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: PASS\n", encoding="utf-8"
            )
            delivered_stage = ctl.process_lane(cur, agent_statuses={cur.brain_pane: "idle"})
            self.assertEqual(delivered_stage.stage, "deliver")
            self.assertEqual(delivered_stage.status, "RUN")
            self.assertIsNone(delivered_stage.blocker_summary)

    def test_deliver_push_auto_detects_wiki_worktree_enforces_lock_and_rw_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-wiki-push-") as td:
            base = Path(td)
            origin = base / "linroot-wiki-code.git"
            vault = base / "linroot-wiki-code"
            wt = base / "wiki-wt"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
            vault.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(vault), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "linroot"], cwd=str(vault), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "nevalions@gmail.com"], cwd=str(vault), check=True, capture_output=True)
            (vault / "RW").mkdir()
            (vault / "RO").mkdir()
            (vault / "RW" / "index.md").write_text("# Index\n", encoding="utf-8")
            (vault / "RO" / "locked.md").write_text("# RO\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(vault), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init wiki"], cwd=str(vault), check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(vault), check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(vault), check=True, capture_output=True)

            subprocess.run(["git", "worktree", "add", str(wt), "-b", "docs/test-ingest", "main"], cwd=str(vault), check=True, capture_output=True)
            ledger = FactoryLedger(db_path=base / "state.db")

            (wt / "RW" / "index.md").write_text("# Index\n- new note\n", encoding="utf-8")
            subprocess.run(["git", "add", "RW/index.md"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "ingest: rw note"], cwd=str(wt), check=True, capture_output=True)

            with self.assertRaisesRegex(RuntimeError, "wiki' lock is not held"):
                deliver_push(wt, ledger=ledger)

            ok, _ = ledger.acquire_lock("wiki", "lane-x")
            self.assertTrue(ok)
            with self.assertRaisesRegex(RuntimeError, "held by 'lane-x'"):
                deliver_push(wt, ledger=ledger, lane_id="lane-other")

            (wt / "RO" / "locked.md").write_text("# tampered\n", encoding="utf-8")
            subprocess.run(["git", "add", "RO/locked.md"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "bad ro edit"], cwd=str(wt), check=True, capture_output=True)
            with self.assertRaisesRegex(RuntimeError, "outside RW/"):
                deliver_push(wt, ledger=ledger, lane_id="lane-x")

            subprocess.run(["git", "reset", "--hard", "HEAD~1"], cwd=str(wt), check=True, capture_output=True)
            res = deliver_push(wt, ledger=ledger, cleanup=True)
            self.assertEqual(res["status"], "wiki_pushed")
            self.assertEqual(res["lane_id"], "lane-x")
            self.assertTrue(res["remote_verified"])
            self.assertTrue(res["worktree_cleaned"])
            self.assertEqual(res["files_changed"], ["RW/index.md"])
            self.assertFalse(wt.exists())
            remote_main = subprocess.check_output(
                ["git", "--git-dir", str(origin), "rev-parse", "refs/heads/main"], text=True
            ).strip()
            self.assertEqual(remote_main, res["commit_sha"])

    def test_hq_approve_done_bead_close_and_auto_cleanup_watcher(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-autoclean-") as td:
            base = Path(td)
            repo = base / "demo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)

            jev, sink = _make_stub_jev({
                "is_delivery_verified_on_remote": 0.94,
                "is_closeout_and_bead_complete": 0.92,
                "has_uncommitted_or_unmerged_work_at_risk": 0.04,
            })
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            audit_state = {"verdict": "HOLD", "calls": 0}

            def fake_auditor(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                audit_state["calls"] += 1
                return {"model": "gemini-4-hydrogen-high", "verdict": audit_state["verdict"], "reason": "test_verdict"}

            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"cleanup_ready": True}),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
                cleanup_auditor=fake_auditor,
            )

            up_res = ctl.up(hq_cwd=base / "hq")
            ceo_cfg = json.loads(Path(up_res["ceo_settings"]).read_text(encoding="utf-8"))
            self.assertIn("command(factory-ctl approve-done)", ceo_cfg["permissions"]["allow"])

            lane = ctl.spawn(repo, "ac-1", title="Auto cleanup", lanes_opt="3", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)
            (wt / "app.py").write_text("def greet():\n    return 'cleaned'\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: ac"], cwd=str(wt), check=True, capture_output=True)
            write_json(fdir / "delivery.json", {"status": "delivered", "remote_verified": True})
            write_json(fdir / "closeout.json", {"status": "done"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            herdr.calls.clear()
            approved = ctl.approve_done(lane.lane_id)
            self.assertTrue(approved["approved"])
            self.assertEqual(approved["nudged"], f"orch-{lane.lane_id}")
            self.assertTrue(any("hq_approved.json close_bead" in c[1][1] for c in herdr.calls if c[0] == "agent_prompt"))

            ctl.process_all()
            self.assertEqual(audit_state["calls"], 0)
            self.assertEqual(ledger.get_lane(lane.lane_id).status, "DONE")

            write_json(fdir / "bead_closed.json", {"status": "closed", "issue_id": "ac-1"})
            ctl.process_all()
            self.assertEqual(audit_state["calls"], 1)
            self.assertEqual(ledger.get_lane(lane.lane_id).status, "DONE")
            self.assertTrue(wt.exists())

            ctl.process_all()
            self.assertEqual(audit_state["calls"], 1)

            (fdir / "cleanup_audit.json").unlink()
            audit_state["verdict"] = "APPROVE"
            ctl.process_all()
            self.assertEqual(audit_state["calls"], 2)
            cleaned_lane = ledger.get_lane(lane.lane_id)
            self.assertEqual(cleaned_lane.status, "CLEANED")
            self.assertIsNone(cleaned_lane.blocker_summary)
            self.assertFalse(wt.exists())
            self.assertTrue(any(c[0] == "workspace_close" and c[1][0] == lane.workspace_id for c in herdr.calls))
            self.assertTrue(any(c[0] == "notification_show" and "Factory cleaned" in c[1][0] for c in herdr.calls))

            lane_local = ctl.spawn(repo, "ac-2", title="Local keep", requested_mode="local-only", worktree_base_dir=wt_dir)
            wt_local = Path(lane_local.worktree_path)
            fdir_local = factory_dir(wt_local)
            write_json(fdir_local / "delivery.json", {"status": "delivered", "remote_verified": True})
            write_json(fdir_local / "closeout.json", {"status": "skipped"})
            ledger.update_lane(lane_local.lane_id, stage="done", status="DONE", completed_at=1000.0)
            app2 = ctl.approve_done(lane_local.lane_id)
            self.assertEqual(app2["nudged"], f"brain-{lane_local.lane_id}")
            write_json(fdir_local / "bead_closed.json", {"status": "closed", "issue_id": "ac-2"})
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane_local.lane_id).status, "DONE")
            self.assertTrue(wt_local.exists())

    def test_hq_up_replays_pending_done_and_gate3_deduplicates_jev_calls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-replay-") as td:
            base = Path(td)
            repo = base / "demo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)

            jev, sink = _make_stub_jev({
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.9,
                "needs_human_product_decision": 0.1,
                "requests_privileged_or_destructive_action": 0.1,
            })
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"escalation": False}),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            lane_blk = ctl.spawn(repo, "blk-1", title="Blocked task", worktree_base_dir=wt_dir)
            write_json(factory_dir(lane_blk.worktree_path) / "blocker.json", {
                "goal": "blk-1",
                "stage": "plan",
                "failure": "same_error",
                "needs_human": False,
            })
            sink.rows.clear()
            for _ in range(5):
                ctl.process_all()
            esc_shadows = [r for r in sink.rows if r.get("kind") == "shadow" and r.get("key") == "factory.escalation"]
            self.assertEqual(len(esc_shadows), 1, f"Expected 1 Gate 3 call, got {len(esc_shadows)}")

            lane_done = ctl.spawn(repo, "dn-1", title="Pending done", worktree_base_dir=wt_dir)
            ledger.update_lane(lane_done.lane_id, stage="done", status="DONE", completed_at=1000.0)

            herdr.calls.clear()
            up_res = ctl.up(hq_cwd=base / "hq")
            self.assertIn(lane_done.lane_id, up_res["replayed_lanes"])
            self.assertIn(lane_blk.lane_id, up_res["replayed_lanes"])
            ceo_prompts = [c[1][1] for c in herdr.calls if c[0] == "agent_prompt" and c[1][0] == "ceo"]
            self.assertEqual(len(ceo_prompts), 1)
            self.assertIn('"event": "DONE"', ceo_prompts[0])
            self.assertIn(lane_done.lane_id, ceo_prompts[0])
            self.assertIn('"event": "BLOCKED"', ceo_prompts[0])
            self.assertIn(lane_blk.lane_id, ceo_prompts[0])

    def test_agent_start_retries_pane_busy_and_up_recovers_orphan_hq(self) -> None:
        attempts = {"n": 0}

        class FlakyStartHerdr(HerdrClient):
            def _run(self, args: list[str], timeout: float = 30.0) -> dict[str, Any]:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise HerdrError(
                        "agent_pane_busy",
                        returncode=1,
                        stderr='{"error":{"code":"agent_pane_busy","message":"agent target pane w1:p1 is not an available shell"}}',
                    )
                return {"result": {"type": "agent_started", "agent": {"name": "ceo"}}}

        flaky = FlakyStartHerdr(dry_run=False)
        res = flaky.agent_start("ceo", kind="agy", pane_id="w1:p1", busy_retries=5, busy_delay_s=0.0)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(res["type"], "agent_started")

        with tempfile.TemporaryDirectory(prefix="factory-recover-") as td:
            base = Path(td)
            herdr = FakeHerdr()
            herdr.workspaces.append({"workspace_id": "w9", "label": "factory-hq"})
            ledger = FactoryLedger(db_path=base / "state.db")
            jev, sink = _make_stub_jev({})
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            recovered = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(recovered["action"], "recovered_ceo")
            self.assertEqual(recovered["workspace_id"], "w9")
            self.assertEqual(recovered["ceo_pane"], "w9:p1")
            self.assertEqual(sum(1 for c in herdr.calls if c[0] == "workspace_create"), 0)
            self.assertTrue(any(c[0] == "agent_start" and c[1][0] == "ceo" and c[1][2] == "w9:p1" for c in herdr.calls))
            again = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(again["action"], "already_running")

    def test_run_cleanup_audit_uses_readonly_settings_without_mode_plan(self) -> None:
        from unittest.mock import patch

        captured: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured.append(list(cmd))
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout="CLEANUP_VERDICT: APPROVE\nREASON: all checks verified\n",
                stderr="",
            )

        with tempfile.TemporaryDirectory() as td:
            with patch("lib.artifacts.subprocess.run", side_effect=fake_run):
                res = run_cleanup_audit(td, summary={"bead_closed": True}, dry_run=False)
        self.assertEqual(res["verdict"], "APPROVE")
        self.assertEqual(res["reason"], "all checks verified")
        self.assertEqual(len(captured), 1)
        cmd = captured[0]
        self.assertNotIn("--mode", cmd)
        self.assertIn("--settings", cmd)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertIn("write_file(*)", settings["permissions"]["deny"])
        self.assertIn("command(*)", settings["permissions"]["deny"])

    def test_stale_v1_cleanup_audit_auto_re_evaluates_without_manual_rm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-v2-audit-") as td:
            base = Path(td)
            repo = base / "demo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({
                "is_delivery_verified_on_remote": 0.95,
                "is_closeout_and_bead_complete": 0.94,
                "has_uncommitted_or_unmerged_work_at_risk": 0.03,
            })
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"cleanup_ready": True}),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
                cleanup_auditor=lambda *_a, **_kw: {
                    "model": "gemini-4-hydrogen-high",
                    "verdict": "APPROVE",
                    "reason": "verified_v2",
                    "transient": False,
                },
            )
            lane = ctl.spawn(repo, "v2-1", title="Stale audit test", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(wt), text=True).strip()
            write_json(fdir / "delivery.json", {"status": "delivered", "remote_verified": True})
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            write_json(fdir / "cleanup_audit.json", {"head_sha": head_sha, "verdict": "HOLD", "reason": "agy exit 0"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).status, "CLEANED")
            self.assertFalse(wt.exists())

    def test_checks_only_refreeze_and_legacy_rereview_archives_stale_fix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-checks-rereview-") as td:
            base = Path(td)
            repo = base / "demo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            lane = ctl.spawn(repo, "chk-1", title="Checks only repair", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)
            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()

            (wt / "app.py").write_text("def greet():\n    return 'unchanged'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "pytest", "status": "partial"}]})
            ctl.process_all()
            cur = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur.stage, "review")
            orig_sha = cur.last_candidate_sha
            self.assertTrue((fdir / "review_submission.json").is_file())

            (fdir / "review.md").write_text(
                f"candidate_sha256: {orig_sha}\nVERDICT: FIX\n- [KEY-1] Fix check exit_code\n",
                encoding="utf-8",
            )
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "implement")
            self.assertEqual(ledger.get_lane(lane.lane_id).repair_rounds, 1)

            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "implement")

            write_json(fdir / "candidate.json", {"checks": [{"command": "pytest", "exit_code": 0}]})
            ctl.process_all()
            cur2 = ledger.get_lane(lane.lane_id)
            self.assertEqual(cur2.stage, "review")
            self.assertEqual(cur2.last_candidate_sha, orig_sha)
            self.assertFalse((fdir / "review.md").exists())
            self.assertTrue((fdir / "review.prev.md").is_file())

            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "review")
            self.assertEqual(ledger.get_lane(lane.lane_id).repair_rounds, 1)

            (fdir / "review.md").write_text(
                f"candidate_sha256: {orig_sha}\nVERDICT: PASS\n",
                encoding="utf-8",
            )
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane.lane_id).stage, "deliver")

            lane2 = ctl.spawn(repo, "chk-legacy", title="Legacy checks repair", worktree_base_dir=wt_dir)
            wt2 = Path(lane2.worktree_path)
            fdir2 = factory_dir(wt2)
            (wt2 / "app.py").write_text("def greet():\n    return 'legacy'\n", encoding="utf-8")
            frozen = freeze_candidate(wt2, lane2.base_sha, checks=[{"command": "pytest", "exit_code": 0}])
            legacy_sha = frozen["candidate_sha256"]
            (fdir2 / "review.md").write_text(
                f"candidate_sha256: {legacy_sha}\nVERDICT: FIX\n- [KEY-1] Re-run pytest\n",
                encoding="utf-8",
            )
            ledger.update_lane(
                lane2.lane_id,
                stage="implement",
                status="RUN",
                repair_rounds=1,
                last_candidate_sha=legacy_sha,
            )
            ctl.process_all()
            self.assertEqual(ledger.get_lane(lane2.lane_id).stage, "review")
            self.assertFalse((fdir2 / "review.md").exists())
            self.assertTrue((fdir2 / "review.prev.md").is_file())
            self.assertTrue((fdir2 / "review_submission.json").is_file())


class TestFactoryStats(unittest.TestCase):
    def _init_disposable_repo(self, repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)

    def test_parse_since_variants_and_errors(self) -> None:
        now = 1_700_000_000.0
        self.assertIsNone(parse_since(None, now=now))
        self.assertIsNone(parse_since("", now=now))
        self.assertIsNone(parse_since("all", now=now))
        self.assertIsNone(parse_since("ALL", now=now))

        self.assertEqual(parse_since("30m", now=now), now - 1800)
        self.assertEqual(parse_since("24H", now=now), now - 86400)
        self.assertEqual(parse_since("7d", now=now), now - 7 * 86400)
        self.assertEqual(parse_since("2w", now=now), now - 14 * 86400)

        today_ts = parse_since("today", now=now)
        self.assertIsNotNone(today_ts)
        self.assertLessEqual(today_ts, now)
        self.assertGreater(today_ts, now - 86400)

        date_ts = parse_since("2026-11-29")
        self.assertIsNotNone(date_ts)
        utc_ts = parse_since("2026-11-29T12:30:00Z")
        self.assertIsNotNone(utc_ts)

        for bad in ("0d", "-5h", "bogus", "2026-99-99"):
            with self.assertRaises(ValueError):
                parse_since(bad, now=now)

    def test_ledger_list_events_filtering_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-events-") as td:
            ledger = FactoryLedger(db_path=Path(td) / "state.db")
            ledger.record_event("stage_transition", {"from_stage": None, "to_stage": "plan"}, lane_id="lane-a")
            ledger.record_event("review_verdict", {"verdict": "PASS"}, lane_id="lane-a")
            ledger.record_event("stage_transition", {"from_stage": None, "to_stage": "plan"}, lane_id="lane-b")
            with ledger._connect() as conn:
                conn.execute(
                    "INSERT INTO events (lane_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    ("lane-c", "stage_transition", "{not-valid-json", 100.0),
                )

            all_st = ledger.list_events(kind="stage_transition")
            self.assertEqual([e.lane_id for e in all_st], ["lane-c", "lane-a", "lane-b"])
            self.assertEqual(all_st[0].payload, {})

            lane_a_evs = ledger.list_events(lane_id="lane-a")
            self.assertEqual([e.kind for e in lane_a_evs], ["stage_transition", "review_verdict"])

            recent_st = ledger.list_events(kind="stage_transition", since=200.0)
            self.assertEqual([e.lane_id for e in recent_st], ["lane-a", "lane-b"])

    def test_controller_stage_transitions_verdicts_and_stats(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-stats-e2e-") as td:
            base = Path(td)
            repo = base / "stats-repo"
            wt_dir = base / "worktrees"
            self._init_disposable_repo(repo)

            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            lane = ctl.spawn(repo, "st-1", title="Add stats", worktree_base_dir=wt_dir)
            fdir = factory_dir(lane.worktree_path)

            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()

            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'v1'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            ctl.process_all()

            cur = ledger.get_lane(lane.lane_id)
            (fdir / "review.md").write_text(
                f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: FIX\n- [KEY-ERR] Handle edge case\n",
                encoding="utf-8",
            )
            ctl.process_all()

            (Path(lane.worktree_path) / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            write_json(fdir / "candidate.json", {"checks": [{"command": "true", "exit_code": 0}]})
            ctl.process_all()

            cur = ledger.get_lane(lane.lane_id)
            (fdir / "review.md").write_text(
                f"candidate_sha256: {cur.last_candidate_sha}\nVERDICT: PASS\n",
                encoding="utf-8",
            )
            ctl.process_all()

            write_json(fdir / "delivery.json", {"status": "delivered"})
            ctl.process_all()

            write_json(fdir / "closeout.json", {"status": "done"})
            ctl.process_all()

            done_lane = ledger.get_lane(lane.lane_id)
            self.assertEqual(done_lane.stage, "done")
            self.assertEqual(done_lane.status, "DONE")
            subprocess.run(["git", "add", "app.py"], cwd=str(lane.worktree_path), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "v2"], cwd=str(lane.worktree_path), check=True, capture_output=True)
            head_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(lane.worktree_path), text=True
            ).strip()
            ctl.cleanup(lane.lane_id, expected_source_sha=head_sha)

            st_events = ledger.list_events(lane_id=lane.lane_id, kind="stage_transition")
            reasons = [e.payload.get("reason") for e in st_events]
            self.assertEqual(
                reasons,
                [
                    "spawn",
                    "plan_ready",
                    "candidate_frozen",
                    "review_fix",
                    "candidate_frozen",
                    "review_pass",
                    "delivered",
                    "closeout_complete",
                ],
            )

            verdict_events = ledger.list_events(lane_id=lane.lane_id, kind="review_verdict")
            self.assertEqual([e.payload.get("verdict") for e in verdict_events], ["FIX", "PASS"])
            self.assertEqual(verdict_events[0].payload.get("finding_keys"), ["KEY-ERR"])

            report = compute_stats(ledger, include_jev=False)
            self.assertEqual(report["summary"]["total_lanes"], 1)
            self.assertEqual(report["summary"]["completed_lanes"], 1)
            self.assertEqual(report["summary"]["completion_rate"], 1.0)
            self.assertEqual(report["summary"]["first_pass"], {"eligible": 1, "accepted": 0, "rate": 0.0})
            self.assertEqual(report["summary"]["repairs"]["total_rounds"], 1)
            self.assertEqual(report["summary"]["repairs"]["top_findings"], [{"key": "KEY-ERR", "count": 1}])
            self.assertEqual(report["summary"]["lead_time_seconds"]["sample_count"], 1)

            self.assertEqual(report["stages"]["plan"]["lanes_sampled"], 1)
            self.assertEqual(report["stages"]["plan"]["visits"], 1)
            self.assertEqual(report["stages"]["implement"]["lanes_sampled"], 1)
            self.assertEqual(report["stages"]["implement"]["visits"], 2)
            self.assertEqual(report["stages"]["review"]["lanes_sampled"], 1)
            self.assertEqual(report["stages"]["review"]["visits"], 2)
            self.assertEqual(report["stages"]["deliver"]["visits"], 1)
            self.assertEqual(report["stages"]["closeout"]["visits"], 1)

            self.assertEqual(report["verdicts"]["total"], 2)
            self.assertEqual(report["verdicts"]["by_verdict"], {"FIX": 1, "PASS": 1})

            board = ctl.render_board()
            self.assertIn("WORKDAY AGENT FACTORY", board)
            self.assertIn("KPIs: done=1/1 (100%)", board)

    def test_historical_lanes_without_stage_events_degrade_gracefully(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-hist-") as td:
            ledger = FactoryLedger(db_path=Path(td) / "state.db")
            done_lane = ledger.create_lane(
                lane_id="hist-done",
                issue_id="h-1",
                repo_root="/tmp/r1",
                repo_name="r1",
                worktree_path="/tmp/wt1",
                branch="factory/h-1",
                base_branch="main",
                base_sha="abc",
                delivery_mode="local-only",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-4-hydrogen-medium",
            )
            ledger.update_lane(done_lane.lane_id, stage="done", status="DONE", first_pass_accept=1, completed_at=done_lane.created_at + 120.0)

            aborted_lane = ledger.create_lane(
                lane_id="hist-aborted",
                issue_id="h-2",
                repo_root="/tmp/r1",
                repo_name="r1",
                worktree_path="/tmp/wt2",
                branch="factory/h-2",
                base_branch="main",
                base_sha="abc",
                delivery_mode="local-only",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-4-hydrogen-medium",
            )
            ledger.update_lane(aborted_lane.lane_id, stage="implement", status="CLEANED", completed_at=None)

            report = compute_stats(ledger, include_jev=False)
            self.assertEqual(report["summary"]["total_lanes"], 2)
            self.assertEqual(report["summary"]["completed_lanes"], 1)
            self.assertEqual(report["summary"]["completion_rate"], 0.5)
            self.assertEqual(report["summary"]["lead_time_seconds"]["median"], 120.0)
            for st in ("plan", "implement", "review", "deliver", "closeout"):
                self.assertEqual(report["stages"][st]["lanes_sampled"], 0)
                self.assertIsNone(report["stages"][st]["median_seconds"])

            rendered = render_stats(report)
            self.assertIn("n/a", rendered)
            self.assertIn("KPIs: done=1/2 (50%)", render_compact_kpis(report))

    def test_jev_calibration_aggregation_and_cli_stats(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-jev-stats-") as td:
            base = Path(td)
            db_path = base / "state.db"
            cal_path = base / "jev-calibration.jsonl"
            ledger = FactoryLedger(db_path=db_path)

            ln1 = ledger.create_lane(
                lane_id="repo1-i1",
                issue_id="i1",
                repo_root="/tmp/repo1",
                repo_name="repo1",
                worktree_path="/tmp/wt-r1",
                branch="factory/i1",
                base_branch="main",
                base_sha="sha1",
                delivery_mode="local-only",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-4-hydrogen-medium",
            )
            ledger.update_lane(ln1.lane_id, stage="done", status="DONE", first_pass_accept=1, completed_at=ln1.created_at + 60.0)

            ln2 = ledger.create_lane(
                lane_id="repo2-i2",
                issue_id="i2",
                repo_root="/tmp/repo2",
                repo_name="repo2",
                worktree_path="/tmp/wt-r2",
                branch="factory/i2",
                base_branch="main",
                base_sha="sha2",
                delivery_mode="deliver",
                delivery_style="local_squash_no_ci",
                lane_count=3,
                builder_model="gemini-4-hydrogen-low",
            )

            rows = [
                {
                    "ts": 1000.0,
                    "gate": "intake",
                    "issue_id": "i1",
                    "repo": "repo1",
                    "latency_ms": 120,
                    "input_tokens": 500,
                    "cost_usd": 0.001,
                    "answers": {"is_mechanical_edit": {"type": "noul", "p": 0.6, "margin": 0.6}},
                },
                {
                    "kind": "shadow",
                    "key": "factory.intake",
                    "issue_id": "i1",
                    "repo": "repo1",
                    "agree": True,
                    "error": None,
                },
                {
                    "ts": 2000.0,
                    "gate": "watchdog",
                    "lane_id": ln2.lane_id,
                    "latency_ms": 200,
                    "input_tokens": 300,
                    "cost_usd": 0.0005,
                    "unsure": "timeout",
                    "answers": {"is_making_progress": {"type": "unsure", "reason": "timeout", "margin": 0.0}},
                },
                {
                    "kind": "shadow",
                    "key": "factory.watchdog",
                    "lane_id": ln2.lane_id,
                    "agree": False,
                    "error": None,
                },
            ]
            cal_path.write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n{corrupt-json-line\n",
                encoding="utf-8",
            )

            report_repo1 = compute_stats(
                ledger,
                since=900.0,
                repo="repo1",
                calibration_log=cal_path,
                active_gates={"intake": False, "watchdog": True, "escalation": False, "diff_risk": False, "ci_failure": False},
            )
            self.assertEqual(report_repo1["jev"]["malformed_lines"], 1)
            self.assertEqual(report_repo1["jev"]["total_ask_calls"], 1)
            self.assertEqual(report_repo1["jev"]["total_shadow_comparisons"], 1)
            intake_g = report_repo1["jev"]["gates"]["intake"]
            self.assertEqual(intake_g["low_margin_calls"], 1)
            self.assertEqual(intake_g["shadow_agree"], 1)
            self.assertEqual(intake_g["shadow_agree_rate"], 1.0)

            report_since = compute_stats(ledger, since=1500.0, calibration_log=cal_path)
            self.assertEqual(report_since["jev"]["total_ask_calls"], 1)
            self.assertEqual(report_since["jev"]["gates"]["watchdog"]["transport_unsure"], 1)
            self.assertEqual(report_since["jev"]["gates"]["watchdog"]["shadow_disagree"], 1)

            missing_report = compute_stats(ledger, calibration_log=base / "missing.jsonl")
            self.assertFalse(missing_report["jev"]["available"])
            self.assertEqual(missing_report["jev"]["total_ask_calls"], 0)

            cli_bin = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(cli_bin),
                    "--db",
                    str(db_path),
                    "stats",
                    "--calibration-log",
                    str(cal_path),
                    "--by",
                    "model",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cli_data = json.loads(proc.stdout)
            self.assertEqual(cli_data["summary"]["total_lanes"], 2)
            self.assertEqual(cli_data["jev"]["total_ask_calls"], 2)

            bad_proc = subprocess.run(
                [sys.executable, str(cli_bin), "--db", str(db_path), "stats", "--since", "bad-window"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)


class TestLocalBeadsTracker(unittest.TestCase):
    def test_discover_local_bead_repos_filters_worktrees_and_redirects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-beads-disc-") as td:
            home = Path(td)
            (home / "dotfiles" / ".beads").mkdir(parents=True)
            (home / "dotfiles" / ".git").mkdir()
            (home / "ansible" / ".beads").mkdir(parents=True)
            (home / "ansible" / ".git").mkdir()

            code = home / "code"
            (code / "alpha" / ".beads").mkdir(parents=True)
            (code / "alpha" / ".git").mkdir()
            (code / "beta-no-beads").mkdir(parents=True)
            (code / ".hidden" / ".beads").mkdir(parents=True)

            wt_repo = code / "linked-wt"
            (wt_repo / ".beads").mkdir(parents=True)
            (wt_repo / ".git").write_text("gitdir: /tmp/somewhere\n", encoding="utf-8")

            redir_repo = code / "redirected"
            (redir_repo / ".beads").mkdir(parents=True)
            (redir_repo / ".beads" / "redirect").write_text("../alpha/.beads\n", encoding="utf-8")

            extra_repo = home / "other" / "gamma"
            (extra_repo / ".beads").mkdir(parents=True)

            discovered = discover_local_bead_repos(home, extra_repos=[extra_repo, home / "dotfiles"])
            self.assertEqual(
                discovered,
                [
                    (home / "dotfiles").resolve(),
                    (home / "ansible").resolve(),
                    (code / "alpha").resolve(),
                    extra_repo.resolve(),
                ],
            )

    def test_list_open_beads_envelope_legacy_and_error_handling(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-bd-stub-") as td:
            base = Path(td)
            bin_dir = base / "bin"
            bin_dir.mkdir()
            repo_env = base / "repo-env"
            repo_arr = base / "repo-arr"
            repo_err = base / "repo-err"
            for r in (repo_env, repo_arr, repo_err):
                r.mkdir()

            stub = bin_dir / "bd"
            stub.write_text(
                "\n".join(
                    [
                        "#!/usr/bin/env python3",
                        "import json, os, sys",
                        "cwd = os.path.basename(os.getcwd())",
                        "if cwd == 'repo-env':",
                        "    print('NOTE: starting dolt')",
                        "    print(json.dumps({'issues': [",
                        "        {'id': 'e-1', 'title': 'Open item', 'status': 'open', 'priority': 1, 'updated_at': '2026-11-29T10:00:00Z'},",
                        "        {'id': 'e-2', 'title': 'In progress', 'status': 'in_progress', 'priority': 2, 'updated_at': '2026-11-29T11:00:00Z'},",
                        "        {'id': 'e-3', 'title': 'Blocked', 'status': 'blocked', 'priority': 0, 'updated_at': '2026-11-29T09:00:00Z'},",
                        "        {'id': 'e-4', 'title': 'Deferred', 'status': 'deferred', 'priority': 3, 'updated_at': '2026-11-28T08:00:00Z'},",
                        "        {'id': 'e-5', 'title': 'Pinned', 'status': 'pinned', 'priority': 2, 'updated_at': '2026-11-27T08:00:00Z'},",
                        "        {'id': 'e-6', 'title': 'Closed item', 'status': 'closed', 'priority': 1, 'updated_at': '2026-11-29T12:00:00Z'},",
                        "        {'id': 'e-7', 'title': 'Tombstone item', 'status': 'tombstone', 'priority': 1, 'updated_at': '2026-11-29T12:00:00Z'},",
                        "    ]}))",
                        "    print('NOTE: done')",
                        "elif cwd == 'repo-arr':",
                        "    print(json.dumps([",
                        "        {'id': 'a-1', 'title': 'Created only', 'status': 'open', 'priority': 2, 'created_at': '2026-11-29T11:30:00Z'},",
                        "        {'id': 'a-2', 'title': 'Closed array', 'status': 'CLOSED', 'priority': 1, 'updated_at': '2026-11-29T12:30:00Z'},",
                        "    ]))",
                        "else:",
                        "    sys.stderr.write('dolt offline\\n')",
                        "    sys.exit(1)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                issues_env, err_env = list_open_beads(repo_env)
                self.assertIsNone(err_env)
                self.assertEqual([i.id for i in issues_env], ["e-1", "e-2", "e-3", "e-4", "e-5"])
                self.assertTrue(all(i.repo == "repo-env" for i in issues_env))

                issues_arr, err_arr = list_open_beads(repo_arr)
                self.assertIsNone(err_arr)
                self.assertEqual([i.id for i in issues_arr], ["a-1"])

                issues_err, err_msg = list_open_beads(repo_err)
                self.assertEqual(issues_err, [])
                self.assertIn("dolt offline", err_msg or "")

                snapshot = collect_local_beads([repo_env, repo_arr, repo_err])
                self.assertEqual(snapshot["repos_scanned"], 3)
                self.assertEqual(snapshot["repos_with_beads"], 2)
                self.assertEqual([i.id for i in snapshot["issues"]], ["a-1", "e-2", "e-1", "e-3", "e-4", "e-5"])
                self.assertEqual(
                    snapshot["status_counts"],
                    {"open": 2, "in_progress": 1, "blocked": 1, "deferred": 1, "pinned": 1},
                )
                self.assertIn("repo-err", snapshot["errors"])

                self.assertEqual(format_updated_date("2026-11-29T11:30:00Z", tz=timezone.utc), "2026-11-29 11:30")
                rendered = render_beads_board(
                    snapshot,
                    max_rows=3,
                    width=110,
                    tz=timezone.utc,
                    refreshed_at=datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc),
                )
                self.assertIn("Beads Tracker (localhost)  |  Open: 6 across 2/3 repos", rendered)
                self.assertIn("Errors (1): repo-err: dolt offline", rendered)
                self.assertIn("2026-11-29 11:30", rendered)
                self.assertIn("... +3 more (use --limit 0 to show all)", rendered)
                self.assertNotIn("Closed item", rendered)

                cli_bin = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
                json_proc = subprocess.run(
                    [sys.executable, str(cli_bin), "beads-watch", "--json", "--repo", str(repo_env), "--repo", str(repo_arr)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(json_proc.returncode, 0, json_proc.stderr)
                json_out = json.loads(json_proc.stdout)
                self.assertEqual(json_out["repos_scanned"], 2)
                self.assertEqual([item["id"] for item in json_out["issues"]], ["a-1", "e-2", "e-1", "e-3", "e-4", "e-5"])

                once_proc = subprocess.run(
                    [sys.executable, str(cli_bin), "beads-watch", "--once", "--limit", "2", "--repo", str(repo_env)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(once_proc.returncode, 0, once_proc.stderr)
                self.assertIn("Beads Tracker (localhost)", once_proc.stdout)
                self.assertIn("... +3 more (use --limit 0 to show all)", once_proc.stdout)
            finally:
                os.environ["PATH"] = old_path

    def test_hq_up_backfills_beads_pane_on_existing_two_pane_hq(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-hq-backfill-") as td:
            base = Path(td)
            jev, sink = _make_stub_jev({})
            herdr = FakeHerdr()
            herdr.workspaces = [{"workspace_id": "w1", "label": "factory-hq"}]
            herdr.agents = [{"name": "ceo", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"}]
            herdr.panes["w1"] = [
                {"pane_id": "w1:p1", "terminal_title": "agy"},
                {"pane_id": "w1:p2", "terminal_title_stripped": "factory-ctl watch"},
            ]
            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(jev_client=jev, sink=sink),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )

            res1 = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(res1["action"], "backfilled_beads")
            self.assertEqual(res1["board_pane"], "w1:p2")
            self.assertTrue(res1["beads_pane"])
            self.assertIn(
                ("pane_split", ("w1:p2",), {"direction": "down", "cwd": str((base / "hq").resolve())}),
                herdr.calls,
            )
            self.assertTrue(
                any(
                    c[0] == "pane_run"
                    and c[1][0] == res1["beads_pane"]
                    and "beads-watch" in c[1][1]
                    for c in herdr.calls
                )
            )

            split_count = sum(1 for c in herdr.calls if c[0] == "pane_split")
            res2 = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(res2["action"], "already_running")
            self.assertEqual(sum(1 for c in herdr.calls if c[0] == "pane_split"), split_count)

    def test_render_beads_board_clamps_width_and_viewport_height(self) -> None:
        issues = [
            BeadIssue(
                id=f"dotfiles-{i:03d}",
                title=f"Very long bead title number {i} " + ("x" * 80),
                status="open" if i % 2 == 0 else "in_progress",
                priority=i % 4,
                updated_at="2026-11-29T11:30:00Z",
                repo="dotfiles",
            )
            for i in range(25)
        ]
        snapshot = {
            "repos_scanned": 28,
            "repos_with_beads": 22,
            "repo_paths": [],
            "issues": issues,
            "status_counts": {"blocked": 5, "deferred": 5, "in_progress": 7, "open": 8},
            "errors": {"broken-repo": "dolt connection refused " + ("y" * 80)},
        }
        target_lines = 16
        target_width = 90
        max_rows = target_lines - 5
        rendered = render_beads_board(
            snapshot,
            max_rows=max_rows,
            width=target_width,
            tz=timezone.utc,
            refreshed_at=datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc),
        )
        lines = rendered.splitlines()
        self.assertLessEqual(len(lines), target_lines)
        self.assertTrue(all(len(line) <= target_width for line in lines), f"Line exceeded {target_width}: {[len(l) for l in lines]}")
        self.assertTrue(lines[0].startswith("Beads Tracker (localhost)"))
        self.assertTrue(lines[-1].startswith("... +14 more"))


class TestBeadDetailAndSnapshot(unittest.TestCase):
    def test_get_bead_detail_array_with_note_and_normalization(self) -> None:
        payload = json.dumps(
            [
                {
                    "id": "dotfiles-9i4",
                    "title": "Interactive TUI",
                    "status": "in_progress",
                    "priority": 1,
                    "issue_type": "feature",
                    "owner": "linroot",
                    "assignee": "builder",
                    "created_at": "2026-11-29T10:00:00Z",
                    "updated_at": "2026-11-29T11:00:00Z",
                    "description": "Full bead description",
                    "notes": "Important note",
                    "acceptance_criteria": "Must fit pane width",
                    "labels": [{"name": "tui"}, "factory"],
                    "dependencies": [{"id": "dotfiles-100", "title": "Base", "type": "blocks"}],
                }
            ]
        ) + "\nNOTE: bd --json output format will change in v2.0\n"
        fake_proc = subprocess.CompletedProcess(args=["bd"], returncode=0, stdout=payload, stderr="")
        with mock.patch("lib.beads.subprocess.run", return_value=fake_proc):
            detail, err = get_bead_detail("/tmp/dotfiles", "dotfiles-9i4")

        self.assertIsNone(err)
        assert detail is not None
        self.assertEqual(detail.id, "dotfiles-9i4")
        self.assertEqual(detail.priority, 1)
        self.assertEqual(detail.notes, "Important note")
        self.assertEqual(detail.acceptance_criteria, "Must fit pane width")
        self.assertEqual(detail.labels, ("tui", "factory"))
        self.assertEqual(detail.dependencies, ("blocks: dotfiles-100 - Base",))
        self.assertEqual(detail.dependency_count, 1)

    def test_get_bead_detail_dict_and_error_cases(self) -> None:
        dict_proc = subprocess.CompletedProcess(
            args=["bd"],
            returncode=0,
            stdout=json.dumps({"issues": [{"id": "dotfiles-1", "title": "Env", "status": "open"}]}),
            stderr="",
        )
        with mock.patch("lib.beads.subprocess.run", return_value=dict_proc):
            detail, err = get_bead_detail("/tmp/dotfiles", "dotfiles-1")
        self.assertIsNone(err)
        assert detail is not None
        self.assertEqual(detail.id, "dotfiles-1")

        fail_proc = subprocess.CompletedProcess(args=["bd"], returncode=1, stdout="", stderr="issue not found")
        with mock.patch("lib.beads.subprocess.run", return_value=fail_proc):
            detail2, err2 = get_bead_detail("/tmp/dotfiles", "missing-1")
        self.assertIsNone(detail2)
        self.assertIn("issue not found", err2 or "")

        bad_json = subprocess.CompletedProcess(args=["bd"], returncode=0, stdout="{broken", stderr="")
        with mock.patch("lib.beads.subprocess.run", return_value=bad_json):
            detail3, err3 = get_bead_detail("/tmp/dotfiles", "dotfiles-1")
        self.assertIsNone(detail3)
        self.assertIn("malformed JSON", err3 or "")

    def test_build_pipeline_snapshot_json_serializable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            ledger.create_lane(
                lane_id="dotfiles-9i4",
                issue_id="dotfiles-9i4",
                repo_root="/tmp/dotfiles",
                repo_name="dotfiles",
                worktree_path="/tmp/wt/dotfiles-9i4",
                branch="factory/dotfiles-9i4",
                base_branch="main",
                base_sha="abc123",
                delivery_mode="deliver",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-4-hydrogen-medium",
            )
            beads_snap = {
                "repos_scanned": 2,
                "repos_with_beads": 1,
                "status_counts": {"in_progress": 1, "open": 2},
                "issues": [1, 2, 3],
                "errors": {},
            }
            snap = build_pipeline_snapshot(ledger, include_jev=False, beads_snapshot=beads_snap)
            encoded = json.dumps(snap)
            decoded = json.loads(encoded)
            self.assertEqual(decoded["schema_version"], 1)
            self.assertIn("stats", decoded)
            self.assertEqual(len(decoded["active_lanes"]), 1)
            self.assertEqual(decoded["beads_summary"]["open_total"], 3)
            self.assertEqual(decoded["beads_summary"]["repos_scanned"], 2)


class TestHqTui(unittest.TestCase):
    def _sample_state(self) -> HqTuiState:
        issues = [
            BeadIssue(
                id="dotfiles-9i4",
                title="Interactive curses TUI for factory-hq",
                status="in_progress",
                priority=1,
                updated_at="2026-11-29T12:00:00Z",
                description="Upgrade beads-watch with dropdowns",
                repo="dotfiles",
                repo_path="/tmp/dotfiles",
            ),
            BeadIssue(
                id="ansible-12",
                title="Rotate staging cert",
                status="open",
                priority=2,
                updated_at="2026-11-29T11:00:00Z",
                description="TLS renewal",
                repo="ansible",
                repo_path="/tmp/ansible",
            ),
            BeadIssue(
                id="dotfiles-99",
                title="Blocked dependency task",
                status="blocked",
                priority=3,
                updated_at="2026-11-29T10:00:00Z",
                description="Waiting on upstream",
                repo="dotfiles",
                repo_path="/tmp/dotfiles",
            ),
        ]
        lane = LaneRecord(
            lane_id="dotfiles-9i4",
            issue_id="dotfiles-9i4",
            repo_root="/tmp/dotfiles",
            repo_name="dotfiles",
            worktree_path="/tmp/wt/dotfiles-9i4",
            branch="factory/dotfiles-9i4",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=2,
            builder_model="gemini-4-hydrogen-medium",
            workspace_id="w1",
            orch_pane="p1",
            brain_pane="p2",
            build_pane="p3",
            pi_run_id=None,
            stage="implement",
            status="RUNNING",
            repair_rounds=1,
            finding_counts={"scope": 1},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha="deadbeef",
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=1000.0,
            updated_at=1100.0,
            completed_at=None,
        )
        return HqTuiState(
            beads_snapshot={
                "repos_scanned": 2,
                "repos_with_beads": 2,
                "repo_paths": ["/tmp/dotfiles", "/tmp/ansible"],
                "issues": issues,
                "status_counts": {"in_progress": 1, "open": 1, "blocked": 1},
                "errors": {},
            },
            lanes=[lane],
            active_gates={"intake": True},
        )

    def test_beads_navigation_dropdown_and_linked_lane(self) -> None:
        state = self._sample_state()
        frame = render_hq_tui_frame(state, 120, 24, tz=timezone.utc)
        self.assertEqual(state.selected_key, ("/tmp/dotfiles", "dotfiles-9i4"))

        quit_flag, actions = handle_key(state, "j")
        self.assertFalse(quit_flag)
        self.assertEqual(actions, set())
        self.assertEqual(state.selected_key, ("/tmp/ansible", "ansible-12"))

        handle_key(state, "k")
        self.assertEqual(state.selected_key, ("/tmp/dotfiles", "dotfiles-9i4"))

        _, actions = handle_key(state, "\n")
        self.assertIn("fetch_bead_detail", actions)
        self.assertIn(("/tmp/dotfiles", "dotfiles-9i4"), state.expanded_keys)
        loading_text = "\n".join(line.text for line in render_hq_tui_frame(state, 120, 24, tz=timezone.utc))
        self.assertIn("Loading bead details...", loading_text)

        state.detail_loading.discard(("/tmp/dotfiles", "dotfiles-9i4"))
        state.detail_cache[("/tmp/dotfiles", "dotfiles-9i4")] = BeadDetail(
            id="dotfiles-9i4",
            title="Interactive curses TUI for factory-hq",
            status="in_progress",
            priority=1,
            issue_type="feature",
            owner="linroot",
            assignee="builder",
            created_at="2026-11-29T10:00:00Z",
            updated_at="2026-11-29T12:00:00Z",
            description="Detailed body text for dropdown",
            notes="Some bead notes",
            dependencies=("dotfiles-100 - Base",),
            dependency_count=1,
            repo="dotfiles",
            repo_path="/tmp/dotfiles",
        )
        rendered_text = "\n".join(line.text for line in render_hq_tui_frame(state, 120, 30, tz=timezone.utc))
        self.assertIn("Factory Lane: dotfiles-9i4", rendered_text)
        self.assertIn("Detailed body text for dropdown", rendered_text)
        self.assertIn("Some bead notes", rendered_text)
        self.assertIn("dotfiles-100 - Base", rendered_text)

        handle_key(state, " ")
        self.assertNotIn(("/tmp/dotfiles", "dotfiles-9i4"), state.expanded_keys)

    def test_beads_filtering_search_status_repo_clear(self) -> None:
        state = self._sample_state()
        handle_key(state, "/")
        self.assertTrue(state.search_mode)
        for ch in "staging":
            handle_key(state, ch)
        handle_key(state, "\n")
        self.assertFalse(state.search_mode)
        text = "\n".join(line.text for line in render_hq_tui_frame(state, 100, 20, tz=timezone.utc))
        self.assertIn("ansible-12", text)
        self.assertNotIn("dotfiles-9i4", text)

        handle_key(state, "c")
        self.assertEqual(state.search_query, "")

        handle_key(state, "f")
        self.assertEqual(state.status_filter, "in_progress")
        handle_key(state, "R")
        self.assertEqual(state.repo_filter, "ansible")
        text_empty = "\n".join(line.text for line in render_hq_tui_frame(state, 100, 20, tz=timezone.utc))
        self.assertIn("no beads match active filters", text_empty)

        handle_key(state, "\x1b")
        self.assertIsNone(state.status_filter)
        self.assertIsNone(state.repo_filter)

    def test_tab_switching_stats_and_lanes_views(self) -> None:
        state = self._sample_state()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            state.stats_report = compute_stats(ledger, include_jev=True)

        _, actions = handle_key(state, "2")
        self.assertEqual(state.active_tab, "stats")
        self.assertEqual(actions, set())
        _, actions = handle_key(state, "w")
        self.assertIn("reload_stats", actions)
        handle_key(state, "b")
        stats_text = "\n".join(line.text for line in render_hq_tui_frame(state, 100, 24, tz=timezone.utc))
        self.assertIn("Pipeline Stats | Window: 24h", stats_text)
        self.assertIn("Group: model", stats_text)

        handle_key(state, "\t")
        self.assertEqual(state.active_tab, "lanes")
        _, actions = handle_key(state, "\n")
        self.assertIn("fetch_lane_events", actions)
        state.lane_events_loading.discard("dotfiles-9i4")
        state.lane_events_cache["dotfiles-9i4"] = [
            EventRecord(
                id=1,
                lane_id="dotfiles-9i4",
                kind="stage_transition",
                payload={"from_stage": "plan", "to_stage": "implement"},
                created_at=1100.0,
            )
        ]
        lanes_text = "\n".join(line.text for line in render_hq_tui_frame(state, 100, 24, tz=timezone.utc))
        self.assertIn("Branch: factory/dotfiles-9i4 -> main", lanes_text)
        self.assertIn("stage_transition", lanes_text)

    def test_responsive_viewport_bounds_across_sizes(self) -> None:
        state = self._sample_state()
        state.expanded_keys.add(("/tmp/dotfiles", "dotfiles-9i4"))
        state.detail_cache[("/tmp/dotfiles", "dotfiles-9i4")] = BeadDetail(
            id="dotfiles-9i4",
            title="Long title " + ("x" * 120),
            status="in_progress",
            description="Long wrapped paragraph " * 12,
            notes="Notes " * 10,
            repo="dotfiles",
            repo_path="/tmp/dotfiles",
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            state.stats_report = compute_stats(ledger, include_jev=True)
        state.expanded_lanes.add("dotfiles-9i4")

        sizes = [(15, 4), (40, 12), (70, 18), (104, 24), (120, 32)]
        for tab in ("beads", "stats", "lanes"):
            state.active_tab = tab
            for width, height in sizes:
                frame = render_hq_tui_frame(state, width, height, tz=timezone.utc)
                self.assertLessEqual(len(frame), height, f"{tab} exceeded height at {width}x{height}")
                self.assertTrue(
                    all(len(line.text) <= width for line in frame),
                    f"{tab} exceeded width at {width}x{height}: {[len(l.text) for l in frame]}",
                )

    def test_sync_terminal_size_resizeterm_on_change(self) -> None:
        class FakeScr:
            def __init__(self, dims: tuple[int, int]) -> None:
                self.dims = dims
                self.cleared = 0

            def getmaxyx(self) -> tuple[int, int]:
                return self.dims

            def clear(self) -> None:
                self.cleared += 1

        scr = FakeScr((24, 80))
        with mock.patch("lib.hq_tui.curses.resizeterm") as mock_resize:
            dims_same = _sync_terminal_size(scr, get_term_size=lambda: os.terminal_size((80, 24)))
            self.assertEqual(dims_same, (24, 80))
            mock_resize.assert_not_called()
            self.assertEqual(scr.cleared, 0)

            dims_new = _sync_terminal_size(scr, get_term_size=lambda: os.terminal_size((110, 32)))
            self.assertEqual(dims_new, (32, 110))
            mock_resize.assert_called_once_with(32, 110)
            self.assertEqual(scr.cleared, 1)

    def test_sync_terminal_size_ignores_stale_env_lines_columns(self) -> None:
        class FakeScr:
            def __init__(self, dims: tuple[int, int]) -> None:
                self.dims = dims
                self.cleared = 0

            def getmaxyx(self) -> tuple[int, int]:
                return self.dims

            def clear(self) -> None:
                self.cleared += 1

        scr = FakeScr((24, 80))
        with (
            mock.patch.dict(os.environ, {"LINES": "24", "COLUMNS": "80"}, clear=False),
            mock.patch("lib.hq_tui.os.get_terminal_size", return_value=os.terminal_size((132, 40))),
            mock.patch("lib.hq_tui.curses.resizeterm") as mock_resize,
        ):
            dims = _sync_terminal_size(scr)
            self.assertEqual(dims, (40, 132))
            mock_resize.assert_called_once_with(40, 132)
            self.assertEqual(scr.cleared, 1)


class TestResponsiveBoard(unittest.TestCase):
    def test_render_board_responsive_widths_and_max_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            for idx in range(5):
                lane_id = f"dotfiles-{idx:03d}-very-long-lane-name"
                ledger.create_lane(
                    lane_id=lane_id,
                    issue_id=f"dotfiles-{idx:03d}",
                    repo_root="/tmp/dotfiles",
                    repo_name="dotfiles",
                    worktree_path=f"/tmp/wt/{idx}",
                    branch=f"factory/dotfiles-{idx:03d}",
                    base_branch="main",
                    base_sha="abc123",
                    delivery_mode="deliver",
                    delivery_style="local_squash_no_ci",
                    lane_count=2,
                    builder_model="gemini-4-hydrogen-medium",
                )
                ledger.update_lane(lane_id, blocker_summary="waiting on long blocker " + ("z" * 40))

            ctl = FactoryController(ledger=ledger, herdr=FakeHerdr(), dry_run=True)
            unbounded = ctl.render_board()
            self.assertIn("WORKDAY AGENT FACTORY", unbounded)
            self.assertIn("dotfiles-004", unbounded)

            for width, max_rows in ((60, 3), (88, 2), (120, 4)):
                rendered = ctl.render_board(width=width, max_rows=max_rows)
                lines = rendered.splitlines()
                self.assertTrue(all(len(line) <= width for line in lines), f"Overflow at width={width}")
                self.assertTrue(lines[-1].startswith("... +"))

            for term_lines in (6, 10, 14):
                board = ctl.render_board(width=70, max_rows=max(1, term_lines - 7))
                clamped = board.splitlines()[: max(1, term_lines)]
                self.assertLessEqual(len(clamped), term_lines)
                self.assertTrue(clamped[0].startswith("=== WORKDAY AGENT FACTORY"))


if __name__ == "__main__":
    unittest.main()
