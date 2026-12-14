"""Tests for Factory Deployments monitor, sidebar session, TUI, and autonomous persistent-fix remediation."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = ROOT / "factory/.config/factory"
FACTORY_CTL = ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.controller import FactoryController  # noqa: E402
from lib.deployments_tui import (  # noqa: E402
    DeploymentsTuiState,
    handle_deployments_key,
    hydrate_deployments_from_snapshot,
    render_deployments_tui_frame,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.hq_snapshot import build_hq_snapshot  # noqa: E402
from lib.ledger import FactoryLedger, ReleaseRecord  # noqa: E402
from lib.releases import (  # noqa: E402
    DEPLOY_FAILED_ESCALATED_PREFIX,
    ReleasesConfig,
    build_release_remediation_bead,
    classify_remediation_target,
    is_release_auto_remediable,
    load_releases_config,
    save_releases_config,
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def _sample_release(
    *,
    release_id: str = "news-writer-801af2b6",
    repo_root: str = "/tmp/news-writer",
    repo_name: str = "news-writer",
    status: str = "rollout_failed",
    error_summary: str = "pod news-writer-backend CrashLoopBackOff",
    rollout_detail: str = "pod news-writer-backend CrashLoopBackOff",
    last_notified_key: str | None = None,
    deploy_log_path: str | None = None,
) -> ReleaseRecord:
    now = time.time()
    return ReleaseRecord(
        release_id=release_id,
        lane_id="news-writer-bd-1",
        issue_id="bd-1",
        repo_root=repo_root,
        repo_name=repo_name,
        repo_slug="linroot/news-writer",
        base_branch="main",
        commit_sha="801af2b611112222333344445555666677778888",
        pr_number=42,
        pr_url="https://git.example/linroot/news-writer/pulls/42",
        tag="v0.2.131",
        status=status,
        ci_state="failure" if status == "ci_failed" else "success",
        ci_checks={"build (push)": "failure" if status == "ci_failed" else "success"},
        failed_checks=["build (push)"] if status == "ci_failed" else [],
        risk_flags=[],
        stages=[
            {
                "name": "prod-bay",
                "overlay": "news-writer/overlays/prod",
                "cluster": "bay",
                "kustomization": "news-writer",
                "namespace": "news-writer",
                "images": ["news-writer-backend"],
                "auto_deploy": False,
                "hold": False,
            }
        ],
        current_stage_idx=0,
        deploy_mode="manual",
        deploy_pid=None,
        deploy_log_path=deploy_log_path,
        kube_pr_number=None,
        kube_pr_url=None,
        kube_merge_sha=None,
        previous_pins={"news-writer-backend": "v0.2.130"},
        rollback_cmd="bash scripts/bump-image.sh --overlay news-writer/overlays/prod news-writer-backend=v0.2.130",
        rollout_detail=rollout_detail,
        last_notified_key=last_notified_key,
        error_summary=error_summary,
        created_at=now - 120,
        updated_at=now - 10,
        completed_at=None,
    )


class _FakeHerdr(HerdrClient):
    def __init__(self) -> None:
        super().__init__(dry_run=True)
        self.created: list[str] = []
        self.ran: list[tuple[str, str]] = []
        self.workspaces: list[dict] = []
        self.metadata_calls: list[tuple[str, dict]] = []

    def is_inside_herdr(self) -> bool:
        return True

    def workspace_list(self) -> list[dict]:
        return list(self.workspaces)

    def workspace_create(self, name: str, cwd: str | None = None, focus: bool = True) -> dict:
        self.created.append(name)
        ws_id = f"ws-{len(self.created)}"
        pane_id = f"pane-{len(self.created)}"
        self.workspaces.append({"workspace_id": ws_id, "label": name})
        return {"workspace_id": ws_id, "pane_id": pane_id}

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        return True

    def pane_run(self, pane_id: str, command: str) -> None:
        self.ran.append((pane_id, command))

    def workspace_report_metadata(self, workspace_id: str, tokens: dict, **kwargs) -> bool:
        self.metadata_calls.append((workspace_id, dict(tokens)))
        return True


def _seed_release(ledger: FactoryLedger, rel: ReleaseRecord) -> ReleaseRecord:
    ledger.create_release(
        release_id=rel.release_id,
        lane_id=rel.lane_id,
        issue_id=rel.issue_id,
        repo_root=rel.repo_root,
        repo_name=rel.repo_name,
        repo_slug=rel.repo_slug,
        base_branch=rel.base_branch,
        commit_sha=rel.commit_sha,
        pr_number=rel.pr_number,
        pr_url=rel.pr_url,
        tag=rel.tag,
        status=rel.status,
        ci_state=rel.ci_state,
        risk_flags=list(rel.risk_flags),
        stages=list(rel.stages),
        deploy_mode=rel.deploy_mode,
    )
    return ledger.update_release(
        rel.release_id,
        error_summary=rel.error_summary,
        rollout_detail=rel.rollout_detail,
        last_notified_key=rel.last_notified_key,
        deploy_log_path=rel.deploy_log_path,
        rollback_cmd=rel.rollback_cmd,
    )


class FactoryDeploymentsTests(unittest.TestCase):
    def test_releases_config_auto_remediate_roundtrip_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "releases.json"
            self.assertFalse(load_releases_config(config_path=p, env={}).auto_remediate_failures)
            save_releases_config(
                ReleasesConfig(auto_deploy_dev=True, auto_remediate_failures=True),
                config_path=p,
            )
            loaded = load_releases_config(config_path=p, env={})
            self.assertTrue(loaded.auto_remediate_failures)
            self.assertTrue(loaded.auto_deploy_dev)
            overridden = load_releases_config(config_path=p, env={"FACTORY_AUTO_REMEDIATE_FAILURES": "0"})
            self.assertFalse(overridden.auto_remediate_failures)

    def test_classify_remediation_target_and_bead_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "news-writer"
            kube_dir = Path(tmp) / "kube-lvl47"
            app_dir.mkdir()
            kube_dir.mkdir()

            ci_rel = _sample_release(repo_root=str(app_dir), status="ci_failed", error_summary="pytest failed")
            kind, repo, _ = classify_remediation_target(ci_rel, kube_repo=kube_dir)
            self.assertEqual((kind, repo), ("app", app_dir))

            lint_rel = _sample_release(repo_root=str(app_dir), status="deploy_failed", error_summary="[FAIL] kubeconform error")
            kind, repo, _ = classify_remediation_target(lint_rel, kube_repo=kube_dir)
            self.assertEqual((kind, repo), ("kube", kube_dir))

            img_rel = _sample_release(repo_root=str(app_dir), status="deploy_failed", error_summary="manifest unknown in harbor")
            kind, repo, _ = classify_remediation_target(img_rel, kube_repo=kube_dir)
            self.assertEqual((kind, repo), ("app", app_dir))

            flux_rel = _sample_release(repo_root=str(app_dir), status="rollout_failed", error_summary="Flux ValidationFailed on kustomization")
            kind, repo, _ = classify_remediation_target(flux_rel, kube_repo=kube_dir)
            self.assertEqual((kind, repo), ("kube", kube_dir))

            crash_rel = _sample_release(repo_root=str(app_dir), status="rollout_failed", error_summary="pod CrashLoopBackOff")
            kind, repo, _ = classify_remediation_target(crash_rel, kube_repo=kube_dir)
            self.assertEqual((kind, repo), ("app", app_dir))

            # Explicit operator override beats auto heuristic.
            kind, repo, _ = classify_remediation_target(crash_rel, kube_repo=kube_dir, target_mode="kube")
            self.assertEqual((kind, repo), ("kube", kube_dir))

            spec = build_release_remediation_bead(
                crash_rel,
                target_kind=kind,
                target_repo=repo,
                kube_repo=kube_dir,
                rationale="operator_selected_kube_repo",
                log_tail="ERROR: OOMKilled",
                operator_note="check memory limit",
                auto=True,
            )
            self.assertEqual(spec["priority"], 1)
            self.assertIn("deploy-fix", spec["labels"])
            self.assertIn("factory-auto", spec["labels"])
            self.assertIn("persistent Git-backed fix", spec["description"])
            self.assertIn("without blocking on the user", spec["description"])
            self.assertIn("check memory limit", spec["description"])
            self.assertIn("ERROR: OOMKilled", spec["description"])

    def test_remediate_release_spawns_new_bead_lane_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "news-writer"
            kube_dir = Path(tmp) / "kube-lvl47"
            _init_git_repo(app_dir)
            _init_git_repo(kube_dir)
            log_file = Path(tmp) / "deploy.log"
            log_file.write_text("line 1\n[FAIL] kubeconform invalid schema\n", encoding="utf-8")

            ledger = FactoryLedger(db_path=Path(tmp) / "factory.db")
            herdr = _FakeHerdr()
            ctl = FactoryController(ledger=ledger, herdr=herdr, dry_run=True)
            ctl.releases.kube_repo_override = kube_dir

            rel = _sample_release(
                repo_root=str(app_dir),
                status="deploy_failed",
                error_summary="[FAIL] kubeconform invalid schema",
                last_notified_key=f"{DEPLOY_FAILED_ESCALATED_PREFIX}0:lint_kubeconform",
                deploy_log_path=str(log_file),
            )
            _seed_release(ledger, rel)

            created_beads: list[dict] = []

            def _fake_create_bead(repo_path: Path, title: str, *, description: str = "", priority: int = 2, labels=()):
                bid = f"bd-fix{len(created_beads) + 1}"
                created_beads.append(
                    {"id": bid, "repo": str(repo_path), "title": title, "description": description, "priority": priority, "labels": list(labels)}
                )
                return SimpleNamespace(id=bid, title=title, description=description)

            res = ctl.remediate_release(
                rel.release_id,
                target_mode="auto",
                note="fix kustomize schema",
                auto=False,
                focus=False,
                create_bead_fn=_fake_create_bead,
                worktree_base_dir=Path(tmp) / "worktrees",
            )
            self.assertEqual(res["action"], "spawned")
            self.assertEqual(res["issue_id"], "bd-fix1")
            self.assertEqual(res["target_kind"], "kube")
            self.assertEqual(res["target_repo"], str(kube_dir))
            self.assertEqual(len(created_beads), 1)
            self.assertIn("fix kustomize schema", created_beads[0]["description"])
            self.assertIn("kubeconform invalid schema", created_beads[0]["description"])

            # Second call without force deduplicates onto the active fix lane.
            res2 = ctl.remediate_release(rel.release_id, create_bead_fn=_fake_create_bead)
            self.assertEqual(res2["action"], "already_active")
            self.assertEqual(res2["issue_id"], "bd-fix1")
            self.assertEqual(len(created_beads), 1)

            # Snapshot attaches remediation & deploy_log_tail to the release.
            snap = build_hq_snapshot(
                beads_snapshot={},
                lanes=ledger.list_lanes(active_only=False),
                releases=ledger.list_releases(active_only=False),
                events=ledger.list_events(limit=50),
                alerts=[],
                stats_report=None,
                config_summary={"releases": ReleasesConfig(auto_remediate_failures=True).to_dict()},
            )
            self.assertEqual(snap["deployments"]["counts"]["failed"], 1)
            self.assertEqual(snap["deployments"]["counts"]["remediating"], 1)
            rel_row = snap["releases"][0]
            self.assertEqual(rel_row["remediation"]["issue_id"], "bd-fix1")
            self.assertTrue(rel_row["remediation"]["lane_active"])
            self.assertIn("kubeconform invalid schema", rel_row["deploy_log_tail"])

    def test_auto_remediate_respects_config_transient_gate_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "news-writer"
            kube_dir = Path(tmp) / "kube-lvl47"
            _init_git_repo(app_dir)
            _init_git_repo(kube_dir)

            ledger = FactoryLedger(db_path=Path(tmp) / "factory.db")
            herdr = _FakeHerdr()
            ctl = FactoryController(ledger=ledger, herdr=herdr, dry_run=True)
            ctl.releases.kube_repo_override = kube_dir

            # Un-escalated deploy_failed waits for transient retry first.
            transient_rel = _sample_release(
                release_id="news-writer-transient",
                repo_root=str(app_dir),
                status="deploy_failed",
                error_summary="HTTP 503",
                last_notified_key="deploy_failed:0:1",
            )
            self.assertEqual(is_release_auto_remediable(transient_rel), (False, "awaiting_transient_retry"))

            rollout_rel = _sample_release(
                release_id="news-writer-rollout",
                repo_root=str(app_dir),
                status="rollout_failed",
                error_summary="CrashLoopBackOff",
            )
            _seed_release(ledger, transient_rel)
            _seed_release(ledger, rollout_rel)

            spawned_ids: list[str] = []

            def _fake_create_bead(repo_path: Path, title: str, **kwargs):
                bid = f"bd-auto{len(spawned_ids) + 1}"
                spawned_ids.append(bid)
                return SimpleNamespace(id=bid, title=title, description=kwargs.get("description", ""))

            # Disabled by default -> no spawns.
            wt_dir = Path(tmp) / "worktrees"
            ctl.releases._explicit_releases_config = ReleasesConfig(auto_remediate_failures=False)
            self.assertEqual(ctl._maybe_auto_remediate_failed_releases(create_bead_fn=_fake_create_bead, worktree_base_dir=wt_dir), [])
            self.assertEqual(spawned_ids, [])

            # Enabled -> spawns once for rollout_failed, skips un-escalated deploy_failed.
            ctl.releases._explicit_releases_config = ReleasesConfig(auto_remediate_failures=True)
            res = ctl._maybe_auto_remediate_failed_releases(create_bead_fn=_fake_create_bead, worktree_base_dir=wt_dir)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["action"], "spawned")
            self.assertEqual(res[0]["release_id"], "news-writer-rollout")
            self.assertTrue(res[0]["auto"])

            # Next tick does not re-spawn for the same release scope.
            res2 = ctl._maybe_auto_remediate_failed_releases(create_bead_fn=_fake_create_bead, worktree_base_dir=wt_dir)
            self.assertEqual(res2, [])
            self.assertEqual(len(spawned_ids), 1)

            # Atomic lock prevents concurrent double-spawn before release_remediation_spawned is written.
            rel_race = _sample_release(release_id="news-writer-race", repo_root=str(app_dir), status="rollout_failed")
            _seed_release(ledger, rel_race)
            locked, _ = ledger.acquire_lock("remediate:news-writer-race:stage0:rollout_failed", "other-proc")
            self.assertTrue(locked)
            try:
                race_res = ctl.remediate_release(
                    rel_race.release_id,
                    auto=True,
                    create_bead_fn=_fake_create_bead,
                    worktree_base_dir=wt_dir,
                )
                self.assertEqual(race_res["action"], "already_in_progress")
            finally:
                ledger.release_lock("remediate:news-writer-race:stage0:rollout_failed", "other-proc")

    def test_up_deployments_and_sidebar_badges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "factory.db")
            herdr = _FakeHerdr()
            ctl = FactoryController(ledger=ledger, herdr=herdr, dry_run=True)

            up_res = ctl.up_deployments(hq_cwd=tmp, focus=False)
            self.assertEqual(up_res["action"], "started")
            self.assertEqual(herdr.created, ["factory-deployments"])
            self.assertTrue(any("deployments --watch" in cmd for _, cmd in herdr.ran))

            # Calling again reuses singleton space.
            up_res2 = ctl.up_deployments(hq_cwd=tmp, focus=False)
            self.assertEqual(up_res2["action"], "already_running")
            self.assertEqual(herdr.created, ["factory-deployments"])

            # Sidebar badge reflects clear -> awaiting -> failed.
            ctl._publish_sidebar_stats()
            last_dep = [toks for ws, toks in herdr.metadata_calls if ws == up_res["workspace_id"]][-1]
            self.assertEqual(last_dep.get("factory_stats"), "✓ clear")

            _seed_release(ledger, _sample_release(release_id="rel-wait", status="await_deploy_approval"))
            ctl._publish_sidebar_stats()
            last_dep = [toks for ws, toks in herdr.metadata_calls if ws == up_res["workspace_id"]][-1]
            self.assertEqual(last_dep.get("factory_warn"), "◌1 APPROVE")

            _seed_release(ledger, _sample_release(release_id="rel-fail", status="rollout_failed"))
            ctl._publish_sidebar_stats()
            last_dep = [toks for ws, toks in herdr.metadata_calls if ws == up_res["workspace_id"]][-1]
            self.assertEqual(last_dep.get("factory_alert"), "▲1 FAIL")

    def test_deployments_tui_render_and_fix_composer_keys(self) -> None:
        state = DeploymentsTuiState()
        rel = _sample_release()
        snap = {
            "hq_machine": "bay-claw",
            "deployments": {
                "config": {"auto_deploy_dev": True, "auto_deploy_prod": False, "bypass_risk_gates": False, "auto_remediate_failures": True},
                "recent_events": [],
            },
            "releases": [
                {
                    **rel.to_dict(),
                    "deploy_log_tail": "applying kustomize\nERROR: CrashLoopBackOff",
                }
            ],
            "lanes": [],
            "events": [],
            "fleet": [{"machine": "archlinux", "ok": True}],
        }
        hydrate_deployments_from_snapshot(state, snap)
        frame = render_deployments_tui_frame(state, 120, 36)
        rendered = "\n".join(line.text for line in frame)
        self.assertIn("FACTORY DEPLOYMENTS [HQ:bay-claw] ▲1 FAIL", rendered)
        self.assertIn("AutoFix:ON", rendered)
        self.assertIn("news-writer", rendered)
        self.assertIn("DEPLOY LOG TAIL:", rendered)
        self.assertIn("CrashLoopBackOff", rendered)

        # Open fix composer with 'f', cycle target to 'app', type note, submit with Enter.
        quit_flag, actions = handle_deployments_key(state, "f")
        self.assertFalse(quit_flag)
        self.assertTrue(state.fix_open)
        handle_deployments_key(state, "\t")
        for ch in "check probe":
            handle_deployments_key(state, ch)
        composer_text = "\n".join(line.text for line in render_deployments_tui_frame(state, 100, 24))
        self.assertIn("SPAWN PERSISTENT-FIX FACTORY", composer_text)
        self.assertIn("check probe", composer_text)

        quit_flag, actions = handle_deployments_key(state, "\n")
        self.assertFalse(quit_flag)
        self.assertFalse(state.fix_open)
        self.assertIn("action", actions)
        self.assertEqual(
            state.pending_action,
            {
                "kind": "fix",
                "release_id": rel.release_id,
                "machine": "",
                "target": "app",
                "note": "check probe",
                "force": False,
            },
        )

        # Toggle auto-fix via 'A'.
        quit_flag, actions = handle_deployments_key(state, "A")
        self.assertIn("action", actions)
        self.assertEqual(state.pending_action, {"kind": "toggle_auto_remediate", "enabled": False})

    def test_cli_config_releases_auto_remediate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r_path = Path(tmp) / "releases.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "config",
                    "releases",
                    "--auto-remediate",
                    "true",
                    "--releases-config",
                    str(r_path),
                    "--no-sync",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["config"]["auto_remediate_failures"])
            self.assertTrue(load_releases_config(config_path=r_path, env={}).auto_remediate_failures)

    def test_render_board_shows_active_releases_and_clamps_width(self) -> None:
        from lib.fleet import FleetConfig, RemoteHostSnapshot, _release_from_dict

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "factory.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                fleet_config=FleetConfig(role="master"),
                dry_run=True,
            )
            empty_board = ctl.render_board(width=90)
            self.assertNotIn("Releases in flight:", empty_board)

            r_local = ledger.create_release(
                release_id="rel-local-1",
                repo_root="/tmp/alpha",
                repo_name="alpha",
                commit_sha="1111222233334444",
                tag="v1.0.0",
                status="deploy_failed",
                stages=[{"name": "dev", "overlay": "apps/dev/alpha", "images": ["alpha"]}],
            )
            ledger.update_release(r_local.release_id, current_stage_idx=0, error_summary="boom")
            remote_rel = _release_from_dict(
                {
                    "release_id": "government-tenders-b53ad43b",
                    "repo_root": "/tmp/gt",
                    "repo_name": "government-tenders",
                    "commit_sha": "b53ad43b11112222",
                    "tag": "v0.2.0",
                    "status": "await_deploy_approval",
                    "stages": [{"name": "prod", "overlay": "apps/prod/gt", "images": ["gt"], "hold": True}],
                    "current_stage_idx": 0,
                },
                machine="archlinux",
            )
            ctl._fleet_snapshots = [
                RemoteHostSnapshot(machine="archlinux", ok=True, state="online", releases=[remote_rel]),
            ]
            board = ctl.render_board(width=88)
            self.assertIn("Releases in flight: 2", board)
            self.assertIn("▲1 failed", board)
            self.assertIn("◌1 awaiting", board)
            self.assertIn("archlinux:government-tenders-b53ad43b", board)
            for line in board.splitlines():
                self.assertLessEqual(len(line), 88)

    def test_status_json_and_federated_release_list_and_wait(self) -> None:
        import importlib.machinery
        import importlib.util
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from lib.fleet import FleetConfig, RemoteHostSnapshot, _release_from_dict

        loader = importlib.machinery.SourceFileLoader("factory_ctl_test_mod", str(FACTORY_CTL))
        spec = importlib.util.spec_from_loader("factory_ctl_test_mod", loader)
        assert spec is not None
        fctl = importlib.util.module_from_spec(spec)
        loader.exec_module(fctl)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "master.db"
            ledger = FactoryLedger(db_path=db_path)
            r_dep = ledger.create_release(
                release_id="rel-deployed",
                repo_root="/tmp/alpha",
                repo_name="alpha",
                commit_sha="aaaa1111bbbb2222",
                tag="v1.0.0",
                status="deployed",
                stages=[{"name": "dev", "overlay": "apps/dev/alpha", "images": ["alpha"]}],
            )
            ledger.update_release(r_dep.release_id, current_stage_idx=1)
            ledger.create_release(
                release_id="rel-in-flight",
                repo_root="/tmp/gamma",
                repo_name="gamma",
                commit_sha="cccc3333dddd4444",
                status="watching_ci",
                stages=[{"name": "dev", "overlay": "apps/dev/gamma", "images": ["gamma"]}],
            )
            remote_hold = _release_from_dict(
                {
                    "release_id": "government-tenders-b53ad43b",
                    "repo_root": "/tmp/gt",
                    "repo_name": "government-tenders",
                    "commit_sha": "b53ad43b99990000",
                    "tag": "v0.2.0",
                    "status": "await_deploy_approval",
                    "stages": [{"name": "prod", "overlay": "apps/prod/gt", "images": ["gt"], "hold": True}],
                    "current_stage_idx": 0,
                },
                machine="archlinux",
            )
            remote_fail = _release_from_dict(
                {
                    "release_id": "rel-fail",
                    "repo_root": "/tmp/delta",
                    "repo_name": "delta",
                    "commit_sha": "dddd5555eeee6666",
                    "status": "ci_failed",
                    "error_summary": "test failed",
                },
                machine="archlinux",
            )
            snaps = [
                RemoteHostSnapshot(machine="archlinux", ok=True, state="online", releases=[remote_hold, remote_fail]),
            ]

            with (
                mock.patch.object(fctl, "load_fleet_config", return_value=FleetConfig(role="master")),
                mock.patch.object(fctl, "FactoryLedger", side_effect=lambda *_a, **_kw: FactoryLedger(db_path=db_path)),
                mock.patch.object(fctl, "collect_fleet_snapshots", return_value=snaps),
            ):
                listed = fctl._collect_releases_for_list(SimpleNamespace(local=False, db=None), active_only=True)
                self.assertEqual(
                    {r.release_id for r in listed},
                    {"rel-in-flight", "archlinux:government-tenders-b53ad43b", "archlinux:rel-fail"},
                )
                local_only = fctl._collect_releases_for_list(SimpleNamespace(local=True, db=None), active_only=True)
                self.assertEqual([r.release_id for r in local_only], ["rel-in-flight"])

                # Worker proxy + offline fallback
                with mock.patch.object(fctl, "load_fleet_config", return_value=FleetConfig(role="worker", master="bay-claw")):
                    with mock.patch.object(
                        fctl,
                        "run_remote_factory_json",
                        return_value=[remote_hold.to_dict()],
                    ):
                        proxied = fctl._collect_releases_for_list(SimpleNamespace(local=False, db=None), active_only=True)
                        self.assertEqual([r.release_id for r in proxied], ["archlinux:government-tenders-b53ad43b"])
                    with mock.patch.object(fctl, "run_remote_factory_json", side_effect=RuntimeError("offline")):
                        fallback = fctl._collect_releases_for_list(SimpleNamespace(local=False, db=None), active_only=True)
                        self.assertEqual([r.release_id for r in fallback], ["rel-in-flight"])

                # release wait exit codes
                def _run_wait(target: str) -> tuple[int, dict]:
                    buf = io.StringIO()
                    ns = SimpleNamespace(
                        db=None,
                        dry_run=True,
                        backend=None,
                        release_cmd="wait",
                        target=target,
                        sha=None,
                        timeout=0.0,
                        interval=1.0,
                        tick=False,
                        wait_for_approval=False,
                        local=False,
                        json=True,
                    )
                    with redirect_stdout(buf):
                        rc = fctl.cmd_release(ns)
                    return rc, json.loads(buf.getvalue())

                rc0, p0 = _run_wait("rel-deployed")
                self.assertEqual(rc0, 0)
                self.assertEqual(p0["status"], "deployed")

                rc2, p2 = _run_wait("government-tenders")
                self.assertEqual(rc2, 2)
                self.assertTrue(p2["stage_hold"])
                self.assertEqual(
                    p2["next_action"],
                    "factory-ctl --on archlinux release deploy government-tenders-b53ad43b",
                )

                rc3, p3 = _run_wait("delta")
                self.assertEqual(rc3, 3)
                self.assertEqual(p3["status"], "ci_failed")

                rc4, p4 = _run_wait("gamma")
                self.assertEqual(rc4, 4)
                self.assertEqual(p4["status"], "watching_ci")

                rc1, p1 = _run_wait("nonexistent-repo")
                self.assertEqual(rc1, 1)
                self.assertFalse(p1["found"])

            # cmd_status --json additive releases + releases_summary
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                fleet_config=FleetConfig(role="master"),
                dry_run=True,
            )
            ctl._fleet_snapshots = snaps
            with mock.patch.object(fctl, "_make_controller", return_value=ctl):
                ctl._poll_fleet_master = lambda force=True: snaps  # type: ignore[method-assign]
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_st = fctl.cmd_status(SimpleNamespace(json=True, active_only=True, local=False))
                self.assertEqual(rc_st, 0)
                st_payload = json.loads(buf.getvalue())
                self.assertIn("lanes", st_payload)
                self.assertIn("wiki_lock", st_payload)
                self.assertIn("wiki_queue", st_payload)
                self.assertIn("fleet", st_payload)
                self.assertEqual(st_payload["releases_summary"]["active"], 3)
                self.assertEqual(st_payload["releases_summary"]["awaiting"], 1)
                self.assertEqual(st_payload["releases_summary"]["failed"], 1)
                self.assertEqual(st_payload["releases_summary"]["live"], 1)

    def test_approval_stall_reminder_sidebar_badge_and_auto_open(self) -> None:
        from unittest import mock
        from lib.releases import APPROVAL_STALL_NOTIFY_PREFIX, ReleaseWatcher

        with tempfile.TemporaryDirectory() as tmp:
            r_path = Path(tmp) / "releases.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "config",
                    "releases",
                    "--approval-reminder",
                    "900",
                    "--auto-open",
                    "false",
                    "--releases-config",
                    str(r_path),
                    "--no-sync",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            cfg_out = json.loads(proc.stdout)["config"]
            self.assertEqual(cfg_out["approval_reminder_seconds"], 900.0)
            self.assertFalse(cfg_out["auto_open_deployments"])

            ledger = FactoryLedger(db_path=Path(tmp) / "stall.db")
            herdr = HerdrClient(dry_run=True)
            notifs: list[tuple[str, str | None]] = []
            herdr.notification_show = lambda title, body=None, sound=None, *, space_name=None, pane_id=None: (  # type: ignore[method-assign]
                notifs.append((title, space_name)) or {"ok": True}
            )
            kube_repo = Path(tmp) / "kube-lvl47"
            overlay_dir = kube_repo / "apps/prod/gt"
            overlay_dir.mkdir(parents=True, exist_ok=True)
            (overlay_dir / "kustomization.yaml").write_text("images:\n- name: gt\n  newTag: v0.1.0\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(kube_repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube_repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube_repo), "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube_repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube_repo), "commit", "-m", "init"], check=True, capture_output=True)

            old_ts = time.time() - 2400.0
            rel = ledger.create_release(
                release_id="rel-stall",
                repo_root="/tmp/gt",
                repo_name="government-tenders",
                commit_sha="b53ad43b11112222",
                tag="v0.2.0",
                status="await_deploy_approval",
                stages=[{"name": "prod", "overlay": "apps/prod/gt", "images": ["gt"], "hold": True}],
            )
            ledger.update_release(rel.release_id, current_stage_idx=0)
            with ledger._connect() as conn:
                conn.execute(
                    "UPDATE releases SET created_at = ?, updated_at = ? WHERE release_id = ?",
                    (old_ts, old_ts, rel.release_id),
                )
            watcher = ReleaseWatcher(
                ledger,
                herdr=herdr,
                kube_repo_override=kube_repo,
                releases_config=ReleasesConfig(approval_reminder_seconds=1800.0),
                dry_run=False,
            )
            with mock.patch("lib.releases.resolve_deploy_target") as m_target:
                m_target.return_value = SimpleNamespace(kube_repo=kube_repo)
                r1 = watcher._tick_await_deploy_approval(ledger.get_release("rel-stall"), fetched_kube_repos={kube_repo})
                r2 = watcher._tick_await_deploy_approval(r1, fetched_kube_repos={kube_repo})
            self.assertTrue((r1.last_notified_key or "").startswith(APPROVAL_STALL_NOTIFY_PREFIX))
            self.assertEqual(r1.last_notified_key, r2.last_notified_key)
            self.assertEqual(len(notifs), 1)
            self.assertEqual(notifs[0][1], "factory-deployments")

            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=False)
            dep_sum = ctl._deployments_badge_summary()
            self.assertEqual(dep_sum["awaiting"], 1)
            self.assertEqual(dep_sum["stalled_approvals"], 1)

            # Verify build_hq_snapshot preserves real stage_entered_at duration in attention even after _notify_once bumped updated_at.
            ledger.record_event(
                "release_stage_entered",
                {"release_id": "rel-stall", "stage_idx": 0, "stage": "prod"},
            )
            with ledger._connect() as conn:
                conn.execute(
                    "UPDATE events SET created_at = ? WHERE kind = 'release_stage_entered'",
                    (old_ts,),
                )
            snap = build_hq_snapshot(
                beads_snapshot={"repos_scanned": 0, "repos_with_beads": 0, "issues": [], "status_counts": {}, "errors": {}},
                lanes=[],
                releases=[ledger.get_release("rel-stall")],
                events=ledger.list_events(limit=50),
                alerts=[],
                stats_report=None,
                config_summary={"releases": {"approval_reminder_seconds": 1800.0}},
            )
            rel_att = [a for a in snap["attention"] if a["kind"] == "release" and a["target_id"] == "rel-stall"]
            self.assertEqual(len(rel_att), 1)
            self.assertIn("[hold]", rel_att[0]["detail"])
            self.assertIn("stalled ", rel_att[0]["detail"])
            self.assertNotIn("stalled 0s", rel_att[0]["detail"])

            # Single-shot auto-open deployments
            ctl.herdr.is_inside_herdr = lambda: True  # type: ignore[method-assign]
            ctl._find_existing_hq = lambda: ("ws-hq", "ws-hq")  # type: ignore[method-assign]
            ctl._find_existing_deployments = lambda: None  # type: ignore[method-assign]
            opened: list[bool] = []
            ctl.up_deployments = lambda hq_cwd=None, *, focus=True: opened.append(focus) or {"action": "created"}  # type: ignore[method-assign]
            self.assertTrue(ctl._ensure_deployments_visible_for_release())
            self.assertFalse(ctl._ensure_deployments_visible_for_release())
            self.assertEqual(opened, [False])


if __name__ == "__main__":
    unittest.main()
