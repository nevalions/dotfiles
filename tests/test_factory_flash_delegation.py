"""Tests for DeepSeek Flash (FlashRouter) cleanup audit and version-bump fast-paths."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

FACTORY_LIB_PARENT = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory"
if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib.artifacts import factory_dir, read_json, run_cleanup_audit, write_json  # noqa: E402
from lib.beads import BeadDetail  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.flash_bumps import (  # noqa: E402
    try_flash_pin_bump_fast_path,
    try_flash_renovate_fast_path,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter, load_jevgate  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.llm_router import FlashRouter, LLMProviderSpec  # noqa: E402
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    ProactiveConfig,
    ProactiveTickPlan,
    execute_proactive_plan,
    load_proactive_config,
    save_proactive_config,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(base: Path, *, with_validate: bool = False) -> tuple[Path, Path]:
    origin = base / "origin.git"
    repo = base / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "linroot")
    _git(repo, "config", "user.email", "nevalions@gmail.com")
    agents_text = "This repo has no CI, intentionally.\n"
    if with_validate:
        agents_text += "Run `python3 validate.py` to validate.\n"
    (repo / "AGENTS.md").write_text(agents_text, encoding="utf-8")
    (repo / ".gitignore").write_text(".factory/\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("certifi==2026.10.1\n", encoding="utf-8")
    files_to_add = ["AGENTS.md", ".gitignore", "requirements.txt"]
    if with_validate:
        (repo / "validate.py").write_text(
            "from pathlib import Path\n"
            "txt = Path('requirements.txt').read_text(encoding='utf-8')\n"
            "assert 'certifi==' in txt\n",
            encoding="utf-8",
        )
        files_to_add.append("validate.py")
    _git(repo, "add", *files_to_add)
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")
    return origin, repo


class _StubJev:
    def __init__(self, probs: dict[str, float]) -> None:
        self.jg = load_jevgate()
        self.probs = probs

    def ask(self, _state: str, questions: dict, **_kwargs):
        return {k: self.jg.Noul(self.probs.get(k, 0.5)) for k in questions}


def _make_flash_router(ledger: FactoryLedger | None, responder) -> FlashRouter:
    spec = LLMProviderSpec(
        provider="opencode-go",
        model="deepseek-v4.1-flash",
        base_url="https://opencode.ai/zen/go/v1",
        api_key_env="OPENCODE_GO_API_KEY",
        runtime="opencode_go",
        usage_source="opencode_api",
        extra_headers=(("User-Agent", "opencode/1.0"),),
        requires_opencode_session=True,
        api_key_override="test-key",
    )
    return FlashRouter(providers=(spec,), ledger=ledger, transport=responder)


class TestFlashCleanupAudit(unittest.TestCase):
    def test_cleanup_audit_uses_flash_approve_without_spawning_agy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ledger = FactoryLedger(base / "state.db")
            router = _make_flash_router(
                ledger,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": '{"verdict":"APPROVE","reason":"remote verified and clean"}'}}],
                    "usage": {"prompt_tokens": 90, "completion_tokens": 12},
                },
            )
            with mock.patch("lib.artifacts.subprocess.run") as m_sub:
                res = run_cleanup_audit(base, summary={"lane_id": "lane-1", "bead_closed": True}, dry_run=False, flash_router=router)
            m_sub.assert_not_called()
            self.assertEqual(res["verdict"], "APPROVE")
            self.assertEqual(res["model"], "opencode-go/deepseek-v4.1-flash")
            self.assertEqual(res["runtime"], "opencode_go")
            self.assertTrue(res["usage_recorded"])
            rows = ledger.list_token_usage(lane_id="lane-1", scope="cold_audit")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].runtime, "opencode_go")
            self.assertEqual(rows[0].role, "cleanup")

    def test_cleanup_audit_falls_back_to_agy_on_flash_hold_or_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            router_hold = _make_flash_router(
                None,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": '{"verdict":"HOLD","reason":"double check"}'}}],
                },
            )
            agy_stdout = "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "agy-fb-1", "init": {"model": "gemini-4-hydrogen-high"}}),
                    json.dumps({"event": "result", "result": {"response": "CLEANUP_VERDICT: APPROVE\nREASON: agy verified"}}),
                ]
            )
            with mock.patch(
                "lib.artifacts.subprocess.run",
                return_value=subprocess.CompletedProcess(["agy"], 0, stdout=agy_stdout, stderr=""),
            ) as m_sub:
                res = run_cleanup_audit(base, summary={"lane_id": "lane-2"}, dry_run=False, flash_router=router_hold)
            self.assertEqual(m_sub.call_count, 1)
            self.assertEqual(res["verdict"], "APPROVE")
            self.assertEqual(res["model"], "gemini-4-hydrogen-high")
            self.assertEqual(res["flash_fallback"]["verdict"], "HOLD")

    def test_controller_done_cleanup_does_not_double_record_flash_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base)
            wt_dir = base / "worktrees"
            ledger = FactoryLedger(base / "state.db")
            jev, sink = _StubJev(
                {
                    "is_delivery_verified_on_remote": 0.96,
                    "is_closeout_and_bead_complete": 0.95,
                    "has_uncommitted_or_unmerged_work_at_risk": 0.02,
                }
            ), None
            router = _make_flash_router(
                ledger,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": '{"verdict":"APPROVE","reason":"safe"}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
            )
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"cleanup_ready": True}),
                dry_run=True,
                flash_router=router,
            )
            lane = ctl.spawn(repo, "flash-clean-1", title="Flash cleanup", worktree_base_dir=wt_dir)
            wt = Path(lane.worktree_path)
            fdir = factory_dir(wt)
            head_sha = _git(wt, "rev-parse", "HEAD")
            write_json(fdir / "delivery.json", {"status": "delivered", "remote_verified": True, "commit_sha": head_sha})
            write_json(fdir / "closeout.json", {"status": "done"})
            write_json(fdir / "hq_approved.json", {"approved": True})
            write_json(fdir / "bead_closed.json", {"status": "closed"})
            ledger.update_lane(lane.lane_id, stage="done", status="DONE", completed_at=1000.0)

            ctl.dry_run = False
            real_sub_run = subprocess.run
            seen_cmds: list[list[str]] = []

            def spy_run(cmd, *args, **kwargs):
                seen_cmds.append(list(cmd))
                return real_sub_run(cmd, *args, **kwargs)

            with mock.patch("lib.artifacts.subprocess.run", side_effect=spy_run):
                res = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id))
            self.assertFalse(any(cmd and cmd[0] == "agy" for cmd in seen_cmds))
            self.assertEqual(res.status, "CLEANED")
            rows = ledger.list_token_usage(lane_id=lane.lane_id, scope="cold_audit")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].api_calls, 1)


class _FakeForgejo:
    def __init__(
        self,
        *,
        pr_doc: dict,
        files: list[dict],
        statuses: list[dict],
        diff_text: str,
        live_base_sha: str,
        merge_sha: str = "deadbeef12345678",
        required_contexts: list[str] | None = None,
    ) -> None:
        self.pr_doc = pr_doc
        self.files = files
        self.statuses = statuses
        self.diff_text = diff_text
        self.live_base_sha = live_base_sha
        self.merge_sha = merge_sha
        self.required_contexts = required_contexts if required_contexts is not None else ["CI / lint"]
        self.merged_calls: list[dict] = []

    def get_pull(self, _repo: str, _num: int) -> dict:
        return dict(self.pr_doc)

    def get_branch(self, _repo: str, _branch: str) -> dict:
        return {"commit": {"id": self.live_base_sha}}

    def list_pull_files(self, _repo: str, _num: int) -> list[dict]:
        return list(self.files)

    def get_branch_protection(self, _repo: str, _branch: str) -> dict | None:
        return {"enable_status_check": True, "status_check_contexts": list(self.required_contexts)}

    def list_commit_statuses(self, _repo: str, _sha: str) -> list[dict]:
        return list(self.statuses)

    def get_pull_diff(self, _repo: str, _num: int, **_kw) -> str:
        return self.diff_text

    def merge_pull(self, repo: str, number: int, **kwargs) -> dict:
        self.merged_calls.append({"repo": repo, "number": number, **kwargs})
        return {"sha": self.merge_sha}


class TestFlashRenovateFastPath(unittest.TestCase):
    def _setup_renovate_item(self, ledger: FactoryLedger, repo: Path) -> None:
        ledger.upsert_kube_watch_item(
            fingerprint="renovate:nevalions/kube-lvl47#901",
            source_type="renovate_pr",
            repo_name="kube-lvl47",
            repo_root=str(repo),
            title="[renovate] nevalions/kube-lvl47#901: Update certifi to 2026.11.1",
            bead_id="kube-901",
            pr_number=901,
            head_sha="abc1234",
            triage_action="auto_spawn_renovate",
            status="open",
        )

    def test_renovate_fast_path_merges_tracks_and_closes_bead(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base)
            ledger = FactoryLedger(base / "state.db")
            self._setup_renovate_item(ledger, repo)
            router = _make_flash_router(
                ledger,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [
                        {
                            "message": {
                                "content": '{"approve": true, "reason": "pure patch pin bump", "commit_subject": "chore(deps): update certifi to 2026.11.1 (#901)"}'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 110, "completion_tokens": 25},
                },
            )
            fake_fj = _FakeForgejo(
                pr_doc={
                    "number": 901,
                    "state": "open",
                    "merged": False,
                    "draft": False,
                    "mergeable": True,
                    "title": "Update certifi to 2026.11.1",
                    "body": "Patch update 2026.10.1 -> 2026.10.2",
                    "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/901",
                    "merge_base": "base111",
                    "head": {"ref": "renovate/certifi-2026.x", "sha": "abc1234", "repo": {"full_name": "nevalions/kube-lvl47"}},
                    "base": {"ref": "master", "repo": {"full_name": "nevalions/kube-lvl47"}},
                },
                files=[{"filename": "requirements.txt"}],
                statuses=[{"id": 1, "context": "CI / lint", "status": "success"}],
                diff_text="-certifi==2026.10.1\n+certifi==2026.10.2\n",
                live_base_sha="base111",
            )
            closed: list[tuple[str, str]] = []
            tracked: list[tuple[str, int | None]] = []

            res = try_flash_renovate_fast_path(
                repo,
                "kube-901",
                ledger=ledger,
                flash_router=router,
                forgejo_client_factory=lambda _r: (fake_fj, "nevalions/kube-lvl47"),
                close_bead_fn=lambda _r, iid, **kw: closed.append((iid, kw["reason"])) or {"closed": True},
                track_release_fn=lambda _r, sha, **kw: tracked.append((sha, kw.get("pr_number"))),
                verify_merge_fn=lambda _r, _b, _s: True,
            )
            self.assertTrue(res.handled)
            self.assertEqual(res.pr_number, 901)
            self.assertEqual(res.merge_sha, "deadbeef12345678")
            self.assertEqual(len(fake_fj.merged_calls), 1)
            self.assertEqual(closed[0][0], "kube-901")
            self.assertEqual(tracked, [("deadbeef12345678", 901)])
            self.assertEqual(ledger.get_kube_watch_item("renovate:nevalions/kube-lvl47#901").status, "resolved")

    def test_renovate_fast_path_declines_when_behind_base_or_blocked_or_flash_rejects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base)
            ledger = FactoryLedger(base / "state.db")
            self._setup_renovate_item(ledger, repo)
            router = _make_flash_router(
                ledger,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": '{"approve": false, "reason": "unexpected script change"}'}}],
                },
            )
            behind_fj = _FakeForgejo(
                pr_doc={
                    "number": 901,
                    "state": "open",
                    "merged": False,
                    "draft": False,
                    "title": "Update certifi",
                    "merge_base": "oldbase",
                    "head": {"ref": "renovate/certifi", "sha": "abc1234"},
                    "base": {"ref": "master"},
                },
                files=[{"filename": "requirements.txt"}],
                statuses=[{"id": 1, "context": "CI / lint", "status": "success"}],
                diff_text="+x",
                live_base_sha="newbase",
            )
            r_behind = try_flash_renovate_fast_path(
                repo,
                "kube-901",
                ledger=ledger,
                flash_router=router,
                forgejo_client_factory=lambda _r: (behind_fj, "nevalions/kube-lvl47"),
            )
            self.assertFalse(r_behind.handled)
            self.assertEqual(r_behind.reason, "behind_base")
            self.assertEqual(behind_fj.merged_calls, [])

            reject_fj = _FakeForgejo(
                pr_doc={
                    "number": 901,
                    "state": "open",
                    "merged": False,
                    "draft": False,
                    "title": "Update certifi 2026.10.1 -> 2026.10.2",
                    "merge_base": "samebase",
                    "head": {"ref": "renovate/certifi", "sha": "abc1234"},
                    "base": {"ref": "master"},
                },
                files=[{"filename": "requirements.txt"}],
                statuses=[{"id": 1, "context": "CI / lint", "status": "success"}],
                diff_text="+unexpected",
                live_base_sha="samebase",
            )
            r_declined = try_flash_renovate_fast_path(
                repo,
                "kube-901",
                ledger=ledger,
                flash_router=router,
                forgejo_client_factory=lambda _r: (reject_fj, "nevalions/kube-lvl47"),
            )
            self.assertFalse(r_declined.handled)
            self.assertTrue(r_declined.reason.startswith("flash_declined:"))
            self.assertEqual(reject_fj.merged_calls, [])


class TestFlashPinBumpFastPath(unittest.TestCase):
    def test_pin_bump_fast_path_edits_validates_reviews_and_delivers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, with_validate=True)
            ledger = FactoryLedger(base / "state.db")
            calls: list[str] = []

            def responder(_u, _h, payload, _t):
                sys_msg = payload["messages"][0]["content"]
                calls.append(sys_msg)
                if "surgical version/pin/tag/digest bump edits" in sys_msg:
                    return {
                        "model": "deepseek-v4.1-flash",
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "can_apply": True,
                                            "reason": "safe pin bump",
                                            "commit_subject": "chore: bump certifi to 2026.11.1",
                                            "edits": [
                                                {
                                                    "path": "requirements.txt",
                                                    "old_text": "certifi==2026.10.1",
                                                    "new_text": "certifi==2026.11.1",
                                                }
                                            ],
                                        }
                                    )
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 35},
                    }
                return {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": '{"verdict":"PASS","reason":"clean bump"}'}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 15},
                }

            router = _make_flash_router(ledger, responder)
            closed: list[str] = []
            res = try_flash_pin_bump_fast_path(
                repo,
                "demo-pin-1",
                ledger=ledger,
                flash_router=router,
                title="Bump certifi 2026.10.1 -> 2026.11.1",
                description="Update `requirements.txt` certifi pin to 2026.11.1",
                close_bead_fn=lambda _r, iid, **_kw: closed.append(iid) or {"closed": True},
            )
            self.assertTrue(res.handled, msg=res.reason)
            self.assertEqual(res.kind, "pin_bump")
            self.assertEqual(closed, ["demo-pin-1"])
            _git(repo, "pull", "--ff-only", "origin", "main")
            self.assertIn("certifi==2026.11.1", (repo / "requirements.txt").read_text(encoding="utf-8"))
            self.assertEqual(len(_git(repo, "worktree", "list", "--porcelain").splitlines()), 3)

    def test_pin_bump_fast_path_declines_on_failed_check_or_helm_chart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base, with_validate=True)
            ledger = FactoryLedger(base / "state.db")
            router = _make_flash_router(
                ledger,
                lambda _u, _h, _p, _t: {
                    "model": "deepseek-v4.1-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "can_apply": True,
                                        "reason": "edit breaks check",
                                        "commit_subject": "chore: bad edit",
                                        "edits": [
                                            {
                                                "path": "requirements.txt",
                                                "old_text": "certifi==2026.10.1",
                                                "new_text": "urllib3==2.0.0",
                                            }
                                        ],
                                    }
                                )
                            }
                        }
                    ],
                },
            )
            r_helm = try_flash_pin_bump_fast_path(
                repo,
                "kube-helm-1",
                ledger=ledger,
                flash_router=router,
                title="[kube/bay] HelmChartOutdated traefik 42.1 -> 42.4",
                description="Upgrade Helm chart",
            )
            self.assertFalse(r_helm.handled)
            self.assertEqual(r_helm.reason, "ineligible_for_pin_fast_path")

            r_fail = try_flash_pin_bump_fast_path(
                repo,
                "demo-pin-fail",
                ledger=ledger,
                flash_router=router,
                title="Bump certifi 2026.10.1 -> 2026.11.1",
                description="Update `requirements.txt` certifi pin",
            )
            self.assertFalse(r_fail.handled)
            self.assertTrue(r_fail.reason.startswith("check_failed:"))
            self.assertIn("certifi==2026.10.1", (repo / "requirements.txt").read_text(encoding="utf-8"))


class TestProactiveFastPathIntegration(unittest.TestCase):
    def test_proactive_config_flash_fast_path_persistence_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "proactive.json"
            cfg = ProactiveConfig(enabled=True, flash_fast_path=False)
            save_proactive_config(cfg, config_path=cfg_path)
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertFalse(loaded.flash_fast_path)

            ledger = FactoryLedger(base / "state.db")
            c1 = ProactiveCandidate(
                issue_id="kube-1",
                title="[renovate] kube-lvl47#1: Update certifi",
                priority=2,
                status="open",
                repo="kube-lvl47",
                repo_path=str(base / "kube-lvl47"),
                labels=("auto-factory",),
            )
            c2 = ProactiveCandidate(
                issue_id="kube-2",
                title="Refactor controller",
                priority=2,
                status="open",
                repo="dotfiles",
                repo_path=str(base / "dotfiles"),
                labels=("auto-factory",),
            )
            plan = ProactiveTickPlan(
                execution_mode="standalone",
                active_lanes=0,
                available_slots=2,
                spawn_actions=(c1, c2),
            )
            spawned_ids: list[str] = []

            def fake_fast_path(cand: ProactiveCandidate):
                if cand.issue_id == "kube-1":
                    return {"handled": True, "kind": "renovate_pr", "merge_sha": "abc999"}
                return {"handled": False, "reason": "not_bump"}

            res = execute_proactive_plan(
                plan,
                ledger=ledger,
                spawn_local_fn=lambda _p, iid: spawned_ids.append(iid) or {"lane_id": f"lane-{iid}"},
                fast_path_fn=fake_fast_path,
                dry_run=False,
            )
            self.assertEqual([x["issue_id"] for x in res["fast_pathed"]], ["kube-1"])
            self.assertEqual(spawned_ids, ["kube-2"])

    def test_tick_proactive_remote_worker_flash_bump_relay_and_fallback(self) -> None:
        from lib.beads import BeadIssue
        from lib.fleet import FleetConfig, RemoteHostSnapshot

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "proactive.json"
            save_proactive_config(
                ProactiveConfig(
                    enabled=True,
                    mode="propose_and_labeled",
                    max_auto_lanes=2,
                    flash_fast_path=True,
                    poll_interval_s=0.0,
                ),
                config_path=cfg_path,
            )
            ctl = FactoryController(
                ledger=FactoryLedger(base / "state.db"),
                proactive_config=load_proactive_config(config_path=cfg_path, env={}),
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
            )
            remote_snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                role="worker",
                ok=True,
                max_lanes=2,
                beads_snapshot={
                    "capabilities": {"capable": True},
                    "issues": [
                        BeadIssue(
                            id="kube-r1",
                            title="[renovate] kube-lvl47#901: Update certifi",
                            status="open",
                            priority=2,
                            repo="kube-lvl47",
                            repo_path="/remote/code/kube-lvl47",
                            machine="archlinux",
                        ),
                        BeadIssue(
                            id="kube-r2",
                            title="Bump urllib3",
                            status="open",
                            priority=2,
                            repo="kube-lvl47",
                            repo_path="/remote/code/kube-lvl47",
                            machine="archlinux",
                        ),
                    ],
                    "labeled_issues": {
                        "auto-factory": {
                            "/remote/code/kube-lvl47": ["kube-r1", "kube-r2"],
                        }
                    },
                },
            )
            remote_calls: list[tuple[str, list[str], float]] = []

            def fake_remote_ctl(
                machine: str,
                argv: list[str],
                *,
                hc_binary: str = "hc",
                timeout_s: float = 60.0,
                capture_output: bool = False,
                **_kw,
            ) -> subprocess.CompletedProcess[str]:
                remote_calls.append((machine, list(argv), float(timeout_s)))
                if argv[0] == "flash-bump":
                    if argv[-1] == "kube-r1":
                        return subprocess.CompletedProcess(
                            argv,
                            0,
                            stdout=json.dumps(
                                {
                                    "handled": True,
                                    "kind": "renovate_pr",
                                    "issue_id": "kube-r1",
                                    "merge_sha": "deadbeef",
                                }
                            ),
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        argv,
                        2,
                        stdout=json.dumps({"handled": False, "issue_id": "kube-r2", "reason": "checks_not_green"}),
                        stderr="",
                    )
                if argv[0] == "spawn":
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout=json.dumps({"lane_id": f"lane-{argv[3]}"}),
                        stderr="",
                    )
                raise AssertionError(f"Unexpected remote argv: {argv}")

            with (
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[remote_snap]),
                mock.patch("lib.controller.discover_local_bead_repos", return_value=[]),
                mock.patch("lib.controller.collect_local_beads", return_value={"issues": [], "repo_paths": []}),
                mock.patch("lib.controller.load_fleet_config", return_value=FleetConfig(role="master", host_name="bay-claw")),
                mock.patch("lib.controller.sync_fleet_beads", return_value={"summary": {"ok": True}, "offline_machines": []}),
                mock.patch("lib.controller.run_remote_factory_ctl", side_effect=fake_remote_ctl),
                mock.patch("lib.proactive.run_remote_factory_json") as mock_remote_spawn,
            ):
                mock_remote_spawn.return_value = {"lane_id": "lane-kube-r2"}
                res = ctl.tick_proactive(force=True)

            self.assertEqual([x["issue_id"] for x in res["fast_pathed"]], ["kube-r1"])
            self.assertEqual([x["issue_id"] for x in res["spawned"]], ["kube-r2"])
            self.assertEqual(
                remote_calls,
                [
                    ("archlinux", ["flash-bump", "--repo", "/remote/code/kube-lvl47", "kube-r1"], 150.0),
                    ("archlinux", ["flash-bump", "--repo", "/remote/code/kube-lvl47", "kube-r2"], 150.0),
                ],
            )
            mock_remote_spawn.assert_called_once()
            spawn_args = mock_remote_spawn.call_args
            self.assertEqual(spawn_args.args[0], "archlinux")
            self.assertEqual(spawn_args.args[1], ["spawn", "--repo", "/remote/code/kube-lvl47", "kube-r2", "--no-focus"])

            # Verify exit != 0/2 degrades cleanly to None without crashing _flash_bump_remote.
            with mock.patch(
                "lib.controller.run_remote_factory_ctl",
                return_value=subprocess.CompletedProcess(["flash-bump"], 1, stdout="", stderr="ssh timeout"),
            ):
                self.assertIsNone(ctl._flash_bump_remote("archlinux", "/remote/code/kube-lvl47", "kube-r3"))

    def test_factory_ctl_remote_flash_bump_syncs_master_ledger(self) -> None:
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader

        ctl_path = Path(__file__).resolve().parents[1] / "factory" / ".local" / "bin" / "factory-ctl"
        spec = spec_from_loader("factory_ctl_test_mod", SourceFileLoader("factory_ctl_test_mod", str(ctl_path)))
        assert spec is not None and spec.loader is not None
        ctl_mod = module_from_spec(spec)
        spec.loader.exec_module(ctl_mod)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            ledger = FactoryLedger(db_path)
            ledger.upsert_proactive_proposal(
                dedupe_key="kube-lvl47:kube-99",
                kind="bead",
                issue_id="kube-99",
                title="Bump certifi",
                repo="kube-lvl47",
                repo_path="archlinux:/home/linroot/code/kube-lvl47",
                machine="archlinux",
            )
            ledger.open_alert(
                "Proposal: Bump certifi",
                source="proactive_notify",
                body="Bead: kube-99",
                issue_id="kube-99",
                repo="kube-lvl47",
                dedupe_key="kube-lvl47:kube-99",
            )

            proc = subprocess.CompletedProcess(
                ["hc"],
                0,
                stdout=json.dumps({"handled": True, "kind": "pin_bump", "issue_id": "kube-99"}),
                stderr="",
            )
            with mock.patch.object(ctl_mod, "run_remote_factory_ctl", return_value=proc) as mock_run:
                rc = ctl_mod.main(
                    [
                        "--on",
                        "archlinux",
                        "--db",
                        str(db_path),
                        "flash-bump",
                        "--repo",
                        "/home/linroot/code/kube-lvl47",
                        "kube-99",
                    ]
                )
            self.assertEqual(rc, 0)
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.kwargs.get("timeout_s"), 150.0)
            self.assertTrue(mock_run.call_args.kwargs.get("capture_output"))
            proposals = ledger.list_proactive_proposals()
            self.assertEqual(proposals[0].status, "delivered")
            alerts = ledger.list_alerts()
            self.assertEqual(alerts, [])

    def test_factory_ctl_local_flash_bump_cli_parses_repo_and_issue(self) -> None:
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader

        ctl_path = Path(__file__).resolve().parents[1] / "factory" / ".local" / "bin" / "factory-ctl"
        spec = spec_from_loader("factory_ctl_cli_mod", SourceFileLoader("factory_ctl_cli_mod", str(ctl_path)))
        assert spec is not None and spec.loader is not None
        ctl_mod = module_from_spec(spec)
        spec.loader.exec_module(ctl_mod)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _, repo = _init_repo_with_origin(base)
            db_path = base / "state.db"
            seen: list[tuple[Path, str, bool]] = []

            class DummyCtl:
                def flash_bump(self, repo_path: Path, issue_id: str, *, allow_blocking_ci: bool = True):
                    seen.append((Path(repo_path), issue_id, allow_blocking_ci))
                    return {"handled": False, "issue_id": issue_id, "reason": "declined_test"}

            with mock.patch.object(ctl_mod, "_make_controller", return_value=DummyCtl()):
                rc = ctl_mod.main(["--db", str(db_path), "flash-bump", "--repo", str(repo), "kube-123"])
                self.assertEqual(rc, 2)
                rc2 = ctl_mod.main(["--db", str(db_path), "flash-bump", str(repo), "kube-456"])
                self.assertEqual(rc2, 2)

            self.assertEqual(
                [(p.resolve(), iid, allow) for p, iid, allow in seen],
                [(repo.resolve(), "kube-123", False), (repo.resolve(), "kube-456", False)],
            )


if __name__ == "__main__":
    unittest.main()
