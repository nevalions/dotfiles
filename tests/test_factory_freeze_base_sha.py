from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
PROMPTS_DIR = FACTORY_CFG / "prompts"
FACTORY_CTL_PATH = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import (  # noqa: E402
    deliver_push,
    factory_dir,
    freeze_candidate,
    preflight_candidate,
    read_json,
    resolve_and_validate_base_sha,
    write_json,
)
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import FleetConfig  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter, GateResult  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402


def _load_factory_ctl() -> Any:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_freeze_base_sha_mod", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeHerdr(HerdrClient):
    def __init__(self) -> None:
        super().__init__(dry_run=True)
        self.dry_run = False
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._seq = 0
        self.workspaces: list[dict[str, Any]] = []
        self.agents: list[dict[str, Any]] = []
        self.panes: dict[str, list[dict[str, Any]]] = {}

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    def is_inside_herdr(self) -> bool:
        return True

    def workspace_list(self) -> list[dict[str, Any]]:
        return list(self.workspaces)

    def agent_list(self) -> list[dict[str, Any]]:
        return list(self.agents)

    def workspace_create(self, name: str, cwd: str | None = None, focus: bool = False) -> dict[str, Any]:
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.workspaces.append({"workspace_id": ws, "label": name})
        self.panes[ws] = [{"pane_id": root_pane}]
        self.calls.append(("workspace_create", (name,), {"cwd": cwd, "focus": focus}))
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        self.workspaces = [w for w in self.workspaces if w.get("workspace_id") != workspace_id]
        self.panes.pop(workspace_id, None)
        self.agents = [a for a in self.agents if a.get("workspace_id") != workspace_id]
        self.calls.append(("workspace_close", (workspace_id,), {}))
        return {"ok": True}

    def worktree_create(
        self,
        cwd: str,
        branch: str,
        base: str | None = None,
        label: str | None = None,
        path: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        if path:
            cmd = ["git", "worktree", "add", path, "-b", branch]
            if base:
                cmd.append(base)
            subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.panes[ws] = [{"pane_id": root_pane}]
        self.calls.append(("worktree_create", (cwd, branch), {"base": base, "label": label, "path": path}))
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def worktree_open(
        self,
        cwd: str,
        path: str,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        ws = self._next("w")
        root_pane = f"{ws}:p1"
        self.panes[ws] = [{"pane_id": root_pane}]
        self.calls.append(("worktree_open", (cwd, path), {"branch": branch, "label": label, "focus": focus}))
        return {"result": {"workspace": {"workspace_id": ws}, "root_pane": {"pane_id": root_pane}}}

    def workspace_report_metadata(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("workspace_report_metadata", args, kwargs))
        return {"ok": True}

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        if not workspace_id:
            return []
        if workspace_id in self.panes:
            return [dict(p) for p in self.panes[workspace_id]]
        return [{"pane_id": f"{workspace_id}:p1"}]

    def pane_split(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        ws = pane_id.split(":")[0]
        new_pane = f"{ws}:{self._next('p')}"
        self.panes.setdefault(ws, [{"pane_id": f"{ws}:p1"}]).append({"pane_id": new_pane})
        self.calls.append(("pane_split", (pane_id,), {"direction": direction, "cwd": cwd}))
        return {"result": {"pane": {"pane_id": new_pane}}}

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        self.calls.append(("pane_run", (pane_id, command), {}))
        return {"ok": True}

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        self.calls.append(("pane_close", (pane_id,), {}))
        return {"ok": True}

    def pane_read(self, pane_id: str, lines: int = 80) -> str:
        return ""

    def agent_start(
        self,
        name: str,
        kind: str,
        pane_id: str,
        args: list[str] | None = None,
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        ws = pane_id.split(":", 1)[0] if ":" in pane_id else "w1"
        self.agents = [a for a in self.agents if a.get("name") != name]
        self.agents.append({"name": name, "pane_id": pane_id, "workspace_id": ws, "agent_status": "idle"})
        self.calls.append(("agent_start", (name, kind, pane_id), {"args": args}))
        return {"ok": True}

    def agent_prompt(self, target: str, text: str, wait: bool = False, timeout_ms: int | None = None) -> dict[str, Any]:
        self.calls.append(("agent_prompt", (target, text), {"wait": wait}))
        return {"ok": True}

    def agent_stop(self, name: str) -> dict[str, Any]:
        self.agents = [a for a in self.agents if a.get("name") != name]
        self.calls.append(("agent_stop", (name,), {}))
        return {"ok": True}

    def notification_show(self, title: str, body: str | None = None, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("notification_show", (title,), {"body": body, **kwargs}))
        return {"ok": True}

    def notify(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("notify", args, kwargs))
        return {"ok": True}


class _RecordingJev(FactoryJevRouter):
    def __init__(self) -> None:
        super().__init__(jev_client=None, sink=None)
        self.gate4_calls: list[dict[str, Any]] = []

    def gate6_cleanup_ready(
        self,
        **kwargs: Any,
    ) -> GateResult:
        return GateResult(
            gate="cleanup_ready",
            active=True,
            decision={"action": "approve", "reason": "ok"},
            candidate={"action": "approve", "reason": "ok"},
            unsure_keys=(),
            probabilities={"ready_for_cleanup": 0.99},
        )

    def gate4_diff_risk(
        self,
        *,
        lane_id: str,
        candidate_sha: str,
        issue: dict[str, Any],
        diff_text: str,
        changed_paths: list[str],
        computed: dict[str, Any],
        active_override: dict[str, Any] | None = None,
    ) -> GateResult:
        self.gate4_calls.append(
            {
                "lane_id": lane_id,
                "candidate_sha": candidate_sha,
                "diff_text": diff_text,
                "changed_paths": list(changed_paths),
                "computed": dict(computed),
            }
        )
        return GateResult(
            gate="diff_risk",
            active=True,
            decision={"needs_adversarial_review": False, "matches_stated_issue": True, "reason": "clean"},
            candidate={"needs_adversarial_review": False, "matches_stated_issue": True, "reason": "clean"},
            unsure_keys=(),
            probabilities={"matches_stated_issue": 0.99, "needs_adversarial_review": 0.05},
        )


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo_with_origin(base: Path, *, branch: str = "main") -> tuple[Path, Path, Path]:
    origin = base / "origin.git"
    repo = base / "repo"
    wt_dir = base / "worktrees"
    origin.mkdir(parents=True)
    repo.mkdir(parents=True)
    _git(origin, "init", "--bare", "-b", branch)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "upstream.py").write_text("u = 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", branch)
    return origin, repo, wt_dir


def _advance_origin(base: Path, origin: Path, *, branch: str = "main", lines: int = 40) -> str:
    peer = base / f"peer-{_git(origin, 'rev-list', '--count', branch)}"
    subprocess.run(["git", "clone", str(origin), str(peer)], check=True, capture_output=True)
    _git(peer, "config", "user.email", "peer@example.com")
    _git(peer, "config", "user.name", "Peer")
    (peer / "upstream.py").write_text(
        "".join(f"u_{idx} = {idx}\n" for idx in range(lines)),
        encoding="utf-8",
    )
    _git(peer, "add", "upstream.py")
    _git(peer, "commit", "-m", "upstream advance")
    _git(peer, "push", "origin", branch)
    return _git(peer, "rev-parse", "HEAD")


class FactoryFreezeBaseShaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-freeze-base-")
        self.base = Path(self._tmp.name)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "FACTORY_FLEET_CONFIG": str(self.base / "fleet.json"),
                "FACTORY_PROACTIVE_CONFIG": str(self.base / "proactive.json"),
                "FACTORY_KUBE_WATCH_CONFIG": str(self.base / "kube-watch.json"),
                "FACTORY_THINKER_WATCH_CONFIG": str(self.base / "thinker-watch.json"),
                "FACTORY_WIKI_CONFIG": str(self.base / "wiki.json"),
                "FACTORY_EXPERIMENTS_CONFIG": str(self.base / "experiments.json"),
                "FACTORY_JEV_ACTIVE_GATES": "none",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "XDG_CONFIG_HOME": str(self.base / "xdg-config"),
            },
        )
        self._env_patch.start()
        self.fctl = _load_factory_ctl()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_controller(self, db_path: Path) -> tuple[FactoryController, _FakeHerdr, _RecordingJev]:
        ledger = FactoryLedger(db_path=db_path)
        herdr = _FakeHerdr()
        jev = _RecordingJev()
        ctl = FactoryController(
            ledger=ledger,
            herdr=herdr,
            jev=jev,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            fleet_config=FleetConfig(role="standalone", host_name="test-host"),
        )
        return ctl, herdr, jev

    def _spawn_to_implement(
        self,
        ctl: FactoryController,
        repo: Path,
        wt_dir: Path,
        issue_id: str,
    ) -> Any:
        lane = ctl.spawn(repo, issue_id, title=f"Fix {issue_id}", lanes_opt="3", worktree_base_dir=wt_dir)
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)
        (fdir / "plan.md").write_text("Plan\n", encoding="utf-8")
        lane = ctl.process_lane(lane, agent_statuses={lane.brain_pane: "idle"})
        self.assertEqual(lane.stage, "implement")
        return lane

    def _freeze_args(
        self,
        wt: Path,
        base_sha: str,
        *,
        db_path: Path,
        advance: bool = True,
        dry_run: bool = False,
        summary: str = "Clean 1-file edit.",
    ) -> argparse.Namespace:
        return argparse.Namespace(
            worktree=str(wt),
            base_sha=base_sha,
            checks_json=json.dumps([{"command": "true", "exit_code": 0}]),
            summary=summary,
            advance=advance,
            dry_run=dry_run,
            db=str(db_path),
            prompts_dir=str(PROMPTS_DIR),
        )

    def test_cmd_freeze_rebase_short_sha_advance_preserves_clean_diff_and_persists_all_stores(self) -> None:
        origin, repo, wt_dir = _init_repo_with_origin(self.base, branch="master")
        db_path = self.base / "state.db"
        ctl, herdr, jev = self._make_controller(db_path)
        lane = self._spawn_to_implement(ctl, repo, wt_dir, "ixn-1")
        initial_base_sha = lane.base_sha
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)

        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat: update x")

        new_origin_sha = _advance_origin(self.base, origin, branch="master", lines=50)
        _git(wt, "fetch", "origin", "master")
        _git(wt, "rebase", "origin/master")

        herdr.agents = [
            {"pane_id": lane.build_pane, "name": f"build-{lane.lane_id}", "agent_status": "working"},
            {"pane_id": lane.brain_pane, "name": f"brain-{lane.lane_id}", "agent_status": "idle"},
        ]

        expected_diff = _git(wt, "diff", "--no-color", new_origin_sha, "--", ".", ":(exclude).factory") + "\n"
        expected_sha = hashlib.sha256(expected_diff.encode("utf-8")).hexdigest()

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(self.fctl, "_make_controller", return_value=ctl),
            mock.patch.object(ctl, "ensure_watch_running_best_effort", side_effect=RuntimeError("watch down")),
            redirect_stdout(stdout_buf),
        ):
            rc = self.fctl.cmd_freeze(
                self._freeze_args(wt, new_origin_sha[:12], db_path=db_path, advance=True)
            )
        self.assertEqual(rc, 0)
        cli_res = json.loads(stdout_buf.getvalue())

        updated_lane = ctl.ledger.get_lane(lane.lane_id)
        cand = read_json(fdir / "candidate.json") or {}
        task = read_json(fdir / "task.json") or {}
        preflight = read_json(fdir / "preflight.json") or {}
        review_sub = read_json(fdir / "review_submission.json") or {}
        diff_bytes = (fdir / "diff.patch").read_bytes()
        diff_sha = hashlib.sha256(diff_bytes).hexdigest()

        self.assertEqual(updated_lane.stage, "review")
        self.assertEqual(updated_lane.base_sha, new_origin_sha)
        self.assertEqual(cand["base_sha"], new_origin_sha)
        self.assertEqual(task["base_sha"], new_origin_sha)
        self.assertEqual(task["initial_base_sha"], initial_base_sha)
        self.assertEqual(preflight["base_sha"], new_origin_sha)
        self.assertEqual(cli_res["base_sha"], new_origin_sha)
        self.assertEqual(cli_res["lane_base_sha"], new_origin_sha)
        self.assertEqual(cli_res["lane_stage"], "review")
        self.assertEqual(cli_res["candidate_sha256"], diff_sha)
        self.assertEqual(cand["candidate_sha256"], diff_sha)
        self.assertEqual(review_sub["candidate_sha256"], diff_sha)
        self.assertEqual(preflight["candidate_sha256"], diff_sha)
        self.assertEqual(diff_sha, expected_sha)
        self.assertNotIn("upstream.py", diff_bytes.decode("utf-8"))
        self.assertIn("app.py", diff_bytes.decode("utf-8"))
        self.assertEqual(len(jev.gate4_calls), 1)
        self.assertIn("app.py", jev.gate4_calls[0]["diff_text"])
        self.assertNotIn("upstream.py", jev.gate4_calls[0]["diff_text"])
        self.assertEqual(jev.gate4_calls[0]["changed_paths"], [])
        events = [e for e in ctl.ledger.list_events(lane_id=lane.lane_id) if e.kind == "lane_base_sha_refreshed"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["old_base_sha"], initial_base_sha)
        self.assertEqual(events[0].payload["new_base_sha"], new_origin_sha)

    def test_process_lane_refreshes_base_sha_across_implement_review_and_deliver(self) -> None:
        for stage_case in ("implement", "review", "deliver"):
            with self.subTest(stage=stage_case):
                case_base = self.base / f"stage-{stage_case}"
                origin, repo, wt_dir = _init_repo_with_origin(case_base)
                ctl, herdr, jev = self._make_controller(case_base / "state.db")
                lane = self._spawn_to_implement(ctl, repo, wt_dir, f"st-{stage_case}")
                initial_base = lane.base_sha
                wt = Path(lane.worktree_path)
                fdir = factory_dir(wt)

                (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
                _git(wt, "add", "app.py")
                _git(wt, "commit", "-m", "feat: v1")

                if stage_case in ("review", "deliver"):
                    first_frozen = freeze_candidate(wt, initial_base, checks=[{"command": "true", "exit_code": 0}])
                    lane = ctl.process_lane(lane, agent_statuses={lane.build_pane: "idle"})
                    self.assertEqual(lane.stage, "review")
                    if stage_case == "deliver":
                        (fdir / "review.md").write_text(
                            f"candidate_sha256: {first_frozen['candidate_sha256']}\nVERDICT: PASS\n",
                            encoding="utf-8",
                        )
                        lane = ctl.process_lane(lane, agent_statuses={lane.brain_pane: "idle"})
                        self.assertEqual(lane.stage, "deliver")

                new_origin_sha = _advance_origin(case_base, origin, lines=35)
                _git(wt, "fetch", "origin", "main")
                _git(wt, "rebase", "origin/main")
                if stage_case in ("review", "deliver"):
                    (wt / "app.py").write_text("x = 3\n", encoding="utf-8")
                    _git(wt, "add", "app.py")
                    _git(wt, "commit", "-m", "feat: v2 after rebase")
                refrozen = freeze_candidate(wt, new_origin_sha, checks=[{"command": "true", "exit_code": 0}])

                if stage_case == "deliver":
                    herdr.agents = [
                        {"pane_id": lane.build_pane, "name": f"build-{lane.lane_id}", "agent_status": "working"},
                        {"pane_id": lane.brain_pane, "name": f"brain-{lane.lane_id}", "agent_status": "idle"},
                    ]
                    updated = ctl.advance_lane(str(wt))
                    assert updated is not None
                else:
                    updated = ctl.process_lane(lane, agent_statuses={lane.build_pane: "idle", lane.brain_pane: "idle"})

                self.assertEqual(updated.stage, "review")
                self.assertEqual(updated.base_sha, new_origin_sha)
                self.assertEqual(updated.last_candidate_sha, refrozen["candidate_sha256"])
                self.assertEqual((read_json(fdir / "candidate.json") or {})["base_sha"], new_origin_sha)
                self.assertEqual((read_json(fdir / "task.json") or {})["base_sha"], new_origin_sha)
                self.assertEqual((read_json(fdir / "task.json") or {})["initial_base_sha"], initial_base)
                self.assertNotIn("upstream.py", (fdir / "diff.patch").read_text(encoding="utf-8"))
                self.assertNotIn("upstream.py", jev.gate4_calls[-1]["diff_text"])
                refreshed = [e for e in ctl.ledger.list_events(lane_id=lane.lane_id) if e.kind == "lane_base_sha_refreshed"]
                self.assertEqual(len(refreshed), 1)

    def test_merge_origin_base_refreshes_cleanly(self) -> None:
        origin, repo, wt_dir = _init_repo_with_origin(self.base)
        db_path = self.base / "state.db"
        ctl, _, _ = self._make_controller(db_path)
        lane = self._spawn_to_implement(ctl, repo, wt_dir, "merge-1")
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)

        (wt / "app.py").write_text("x = 3\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat: merge case")

        new_origin_sha = _advance_origin(self.base, origin, lines=25)
        _git(wt, "fetch", "origin", "main")
        _git(wt, "merge", "--no-edit", "origin/main")

        with mock.patch.object(self.fctl, "_make_controller", return_value=ctl), redirect_stdout(io.StringIO()):
            rc = self.fctl.cmd_freeze(self._freeze_args(wt, new_origin_sha, db_path=db_path, advance=True))
        self.assertEqual(rc, 0)
        updated = ctl.ledger.get_lane(lane.lane_id)
        self.assertEqual(updated.stage, "review")
        self.assertEqual(updated.base_sha, new_origin_sha)
        self.assertNotIn("upstream.py", (fdir / "diff.patch").read_text(encoding="utf-8"))

    def test_anti_forgery_and_validation_failures(self) -> None:
        origin, repo, wt_dir = _init_repo_with_origin(self.base)
        db_path = self.base / "state.db"
        ctl, _, jev = self._make_controller(db_path)
        lane = self._spawn_to_implement(ctl, repo, wt_dir, "sec-1")
        initial_base = lane.base_sha
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)

        (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat: unmerged feature commit")
        feature_head = _git(wt, "rev-parse", "HEAD")

        orig_frozen = freeze_candidate(wt, initial_base, checks=[{"command": "true", "exit_code": 0}])
        orig_diff = (fdir / "diff.patch").read_text(encoding="utf-8")

        with self.assertRaises(ValueError):
            freeze_candidate(wt, feature_head, checks=[{"command": "true", "exit_code": 0}])
        self.assertEqual((fdir / "diff.patch").read_text(encoding="utf-8"), orig_diff)
        self.assertEqual((read_json(fdir / "candidate.json") or {})["base_sha"], initial_base)

        with self.assertRaises(ValueError):
            freeze_candidate(wt, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", checks=[{"command": "true", "exit_code": 0}])

        future_origin_sha = _advance_origin(self.base, origin, lines=20)
        _git(wt, "fetch", "origin", "main")
        with self.assertRaises(ValueError):
            resolve_and_validate_base_sha(
                wt,
                future_origin_sha,
                current_base_sha=initial_base,
                base_branch="main",
                base_ref="origin/main",
            )

        tampered = dict(orig_frozen)
        tampered["base_sha"] = feature_head
        write_json(fdir / "candidate.json", tampered)
        ctl.process_lane(lane, agent_statuses={lane.build_pane: "idle"})
        after_tamper = ctl.ledger.get_lane(lane.lane_id)
        self.assertEqual(after_tamper.base_sha, initial_base)
        self.assertIn("app.py", jev.gate4_calls[-1]["diff_text"])
        rejected = [e for e in ctl.ledger.list_events(lane_id=lane.lane_id) if e.kind == "lane_base_sha_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].payload["attempted_base_sha"], feature_head)

        _git(wt, "rebase", "origin/main")
        with self.assertRaises(ValueError):
            resolve_and_validate_base_sha(
                wt,
                initial_base,
                current_base_sha=future_origin_sha,
                base_branch="main",
                base_ref="origin/main",
            )

    def test_cmd_freeze_advance_surfaces_errors_and_standalone_succeeds(self) -> None:
        origin, repo, wt_dir = _init_repo_with_origin(self.base)
        db_path = self.base / "state.db"
        ctl, _, _ = self._make_controller(db_path)
        lane = self._spawn_to_implement(ctl, repo, wt_dir, "err-1")
        wt = Path(lane.worktree_path)
        (wt / "app.py").write_text("x = 9\n", encoding="utf-8")

        with (
            mock.patch.object(self.fctl, "_make_controller", return_value=ctl),
            mock.patch.object(ctl, "advance_lane", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self.fctl.cmd_freeze(self._freeze_args(wt, lane.base_sha, db_path=db_path, advance=True))

        with (
            mock.patch.object(self.fctl, "_make_controller", return_value=ctl),
            mock.patch.object(ctl, "advance_lane", return_value=None),
        ):
            with self.assertRaisesRegex(RuntimeError, "No active factory lane"):
                self.fctl.cmd_freeze(self._freeze_args(wt, lane.base_sha, db_path=db_path, advance=True))

        standalone = self.base / "standalone"
        standalone.mkdir()
        _git(standalone, "init", "-b", "main")
        _git(standalone, "config", "user.email", "test@example.com")
        _git(standalone, "config", "user.name", "Test")
        (standalone / "a.txt").write_text("1\n", encoding="utf-8")
        _git(standalone, "add", "a.txt")
        _git(standalone, "commit", "-m", "init")
        base_sha = _git(standalone, "rev-parse", "HEAD")
        (standalone / "a.txt").write_text("2\n", encoding="utf-8")

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(self.fctl, "_make_controller", side_effect=RuntimeError("no db")),
            redirect_stdout(stdout_buf),
        ):
            rc = self.fctl.cmd_freeze(self._freeze_args(standalone, base_sha, db_path=db_path, advance=False))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout_buf.getvalue())["base_sha"], base_sha)

        new_origin_sha = _advance_origin(self.base, origin, lines=10)
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat: x9")
        _git(wt, "fetch", "origin", "main")
        _git(wt, "rebase", "origin/main")
        with mock.patch.object(self.fctl, "_make_controller", return_value=ctl), redirect_stdout(io.StringIO()):
            rc = self.fctl.cmd_freeze(self._freeze_args(wt, new_origin_sha, db_path=db_path, advance=False))
        self.assertEqual(rc, 0)
        self.assertEqual(ctl.ledger.get_lane(lane.lane_id).base_sha, new_origin_sha)

    def test_post_rebase_squash_delivery_passes_cleanup_anti_forgery(self) -> None:
        origin, repo, wt_dir = _init_repo_with_origin(self.base)
        db_path = self.base / "state.db"
        ctl, _, _ = self._make_controller(db_path)
        lane = self._spawn_to_implement(ctl, repo, wt_dir, "cln-1")
        wt = Path(lane.worktree_path)
        fdir = factory_dir(wt)

        (wt / "app.py").write_text("x = 42\n", encoding="utf-8")
        _git(wt, "add", "app.py")
        _git(wt, "commit", "-m", "feat: forty-two")

        new_origin_sha = _advance_origin(self.base, origin, lines=30)
        _git(wt, "fetch", "origin", "main")
        _git(wt, "rebase", "origin/main")

        with mock.patch.object(self.fctl, "_make_controller", return_value=ctl), redirect_stdout(io.StringIO()):
            self.fctl.cmd_freeze(self._freeze_args(wt, new_origin_sha, db_path=db_path, advance=True))

        lane = ctl.ledger.get_lane(lane.lane_id)
        self.assertEqual(lane.base_sha, new_origin_sha)
        cand = read_json(fdir / "candidate.json") or {}
        (fdir / "review.md").write_text(
            f"candidate_sha256: {cand['candidate_sha256']}\nVERDICT: PASS\n",
            encoding="utf-8",
        )
        lane = ctl.process_lane(lane, agent_statuses={lane.brain_pane: "idle"})
        self.assertEqual(lane.stage, "deliver")

        _git(repo, "fetch", "origin", "main")
        _git(repo, "reset", "--hard", "origin/main")
        delivery = deliver_push(wt, squash=True, commit_message="feat: forty-two")
        delivered_sha = delivery["commit_sha"]
        self.assertEqual(delivery["status"], "delivered")
        self.assertNotEqual(delivered_sha, lane.base_sha)

        captured_summary: dict[str, Any] = {}

        def _fake_cleanup_auditor(worktree: Path, **kwargs: Any) -> dict[str, Any]:
            captured_summary.update(kwargs.get("summary") or {})
            return {"verdict": "APPROVE", "reason": "ok", "source": "stub"}

        lane = ctl.ledger.update_lane(lane.lane_id, stage="done", status="DONE")
        write_json(fdir / "delivery.json", delivery)
        write_json(fdir / "closeout.json", {"status": "done", "bead_closed": True, "honcho": "saved"})
        write_json(fdir / "hq_approved.json", {"approved": True, "approved_by": "test"})
        ctl.cleanup_auditor = _fake_cleanup_auditor
        with mock.patch.object(ctl, "_is_bead_closed", return_value=True):
            cleaned = ctl._process_done_cleanup(lane)
        self.assertTrue(captured_summary.get("delivered_commit_ancestor_of_origin_base"))
        self.assertTrue(captured_summary.get("squash_delivered"))
        self.assertTrue(captured_summary.get("head_contained_on_remote"))
        self.assertEqual(cleaned.status, "CLEANED")


if __name__ == "__main__":
    unittest.main()
