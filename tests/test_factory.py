"""Unit tests and disposable 2-worktree smoke test for Workday Herdr Agent Factory."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_LIB = FACTORY_CFG / "lib"
PROMPTS_DIR = FACTORY_CFG / "prompts"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import clear_blocker, factory_dir, freeze_candidate, parse_review, preflight_candidate, write_json  # noqa: E402
from lib.beads import BeadIssue, _extract_json, pick_item  # noqa: E402
from lib.controller import FactoryController, _make_lane_id  # noqa: E402
from lib.herdr_client import HerdrClient, HerdrError  # noqa: E402
from lib.jev_questions import (  # noqa: E402
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    FactoryJevRouter,
    load_jevgate,
    load_typesafe_api_key,
)
from lib.ledger import FactoryLedger  # noqa: E402
from lib.repo_policy import copy_worktree_includes, effective_delivery_mode, resolve_repo_policy  # noqa: E402


class FakeHerdr(HerdrClient):
    """Recording fake Herdr client for offline end-to-end tests."""

    def __init__(self) -> None:
        super().__init__(dry_run=True)
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._seq = 0
        self.workspaces: list[dict[str, Any]] = []
        self.agents: list[dict[str, Any]] = []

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
        self.workspaces.append({"workspace_id": ws, "label": name})
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": f"{ws}:p1"}}}

    def workspace_focus(self, workspace_id: str) -> dict:
        self.calls.append(("workspace_focus", (workspace_id,), {}))
        return {"ok": True}

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        self.calls.append(("workspace_move", (workspace_id, insert_index), {}))
        return True

    def workspace_close(self, workspace_id: str) -> dict:
        self.calls.append(("workspace_close", (workspace_id,), {}))
        self.workspaces = [w for w in self.workspaces if w.get("workspace_id") != workspace_id]
        return {"ok": True}

    def worktree_create(self, cwd: str, branch: str, base: str | None = None, label: str | None = None, path: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("worktree_create", (cwd, branch), {"base": base, "label": label, "path": path}))
        ws = self._next("w")
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": f"{ws}:p1"}}}

    def worktree_open(self, cwd: str, path: str, branch: str | None = None, label: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("worktree_open", (cwd, path), {"branch": branch, "label": label, "focus": focus}))
        ws = self._next("w")
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": f"{ws}:p1"}}}

    def pane_split(self, pane_id: str, direction: str = "right", cwd: str | None = None, focus: bool = False) -> dict:
        self.calls.append(("pane_split", (pane_id,), {"direction": direction, "cwd": cwd}))
        ws = pane_id.split(":")[0]
        return {"result": {"pane": {"pane_id": f"{ws}:{self._next('p')}"}}}

    def pane_run(self, pane_id: str, command: str) -> dict:
        self.calls.append(("pane_run", (pane_id, command), {}))
        return {"ok": True}

    def pane_close(self, pane_id: str) -> dict:
        self.calls.append(("pane_close", (pane_id,), {}))
        return {"ok": True}

    def agent_start(self, name: str, kind: str, pane_id: str, args: list[str] | None = None, timeout_ms: int = 30000) -> dict:
        self.calls.append(("agent_start", (name, kind, pane_id), {"args": args}))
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
                any(pid == up_res["board_pane"] and "factory-ctl" in cmd and "watch" in cmd for pid, cmd in pane_runs),
                f"Expected factory-ctl watch in board pane, got {pane_runs}",
            )
            second_up = ctl.up(hq_cwd=base / "hq")
            self.assertEqual(second_up["action"], "already_running")
            self.assertEqual(second_up["workspace_id"], up_res["workspace_id"])
            self.assertEqual(sum(1 for c in herdr.calls if c[0] == "workspace_create"), 1)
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
            self.assertIn(f"write_file({fdir})", lane_cfg["permissions"]["allow"])
            self.assertIn("command(factory-ctl)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(factory/.local/bin/factory-ctl)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(stylua)", lane_cfg["permissions"]["allow"])
            self.assertIn("command(git worktree remove)", lane_cfg["permissions"]["deny"])

            (fdir / "plan.md").write_text("# Plan\n", encoding="utf-8")
            ctl.process_all()

            orig_build = ledger.get_lane(lane.lane_id).build_pane
            orig_brain = ledger.get_lane(lane.lane_id).brain_pane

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

            write_json(fdir / "blocker.json", {"failure": "temp"})
            pf_blocked = preflight_candidate(lane.worktree_path, write_artifact=False)
            self.assertTrue(pf_blocked["has_blocker"])
            self.assertFalse(pf_blocked["ready_for_review"])
            cleared = clear_blocker(lane.worktree_path)
            self.assertTrue(cleared["removed"])
            self.assertFalse((fdir / "blocker.json").exists())
            self.assertFalse(clear_blocker(lane.worktree_path)["removed"])


if __name__ == "__main__":
    unittest.main()
