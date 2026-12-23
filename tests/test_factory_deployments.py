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

    def test_deploy_targets_cover_all_kustomize_apps_and_domain_matching(self) -> None:
        from lib.releases import resolve_deploy_target, stage_image_tag

        with tempfile.TemporaryDirectory() as tmp:
            kube_repo = Path(tmp) / "kube-lvl47"
            (kube_repo / "deploy").mkdir(parents=True)
            (kube_repo / "deploy/auto-deploy.yaml").write_text(
                "apps:\n"
                "  - image: docker.butakov.su/library/videosemka-su-frontend\n"
                "    overlay: videosemka-su/overlays/prod\n"
                "    cluster: bay\n"
                "    kustomization: videosemka-su\n"
                "    hold: false\n"
                "    track: describe\n"
                "  - image: docker.butakov.su/library/custom-site-su-frontend\n"
                "    overlay: custom-site-su/overlays/prod\n"
                "    cluster: bay\n"
                "    kustomization: custom-site-su\n"
                "    hold: false\n"
                "    track: describe\n"
                "  - image: docker.butakov.su/library/another-app-frontend\n"
                "    overlay: another-app/overlays/prod\n"
                "    cluster: bay\n"
                "    kustomization: another-app\n"
                "    hold: false\n"
                "    track: describe\n"
                "  - image: docker.butakov.su/library/statsboards-frontend\n"
                "    overlay: stats/overlays/dev\n"
                "    cluster: bay\n"
                "    kustomization: stats-dev\n"
                "    hold: false\n"
                "    track: describe\n"
                "    tag_prefix: dev-\n",
                encoding="utf-8",
            )
            cfg_path = FACTORY_CFG_DIR / "deploy-targets.json"
            for repo_name, expected_overlay in [
                ("government-tenders", "government-tenders/overlays/prod"),
                ("thinker", "thinker/overlays/prod"),
                ("videosemka.su", "videosemka-su/overlays/prod"),
                ("videooperator.su", "videooperator-su/overlays/prod"),
                ("ochistka-musoroprovoda.ru", "ochistka-musoroprovoda/overlays/prod"),
                ("stream-cms", "streaming"),
                ("uploader", "portal-media/overlays/prod"),
                ("portal-contact", "videooperator-su/overlays/prod"),
                ("lenobl-announces", "lenobl-announces"),
                ("stream-controller", "streaming"),
                ("portals", "portal-media/overlays/prod"),
                ("agent-ui", "agent-ui/overlays/prod"),
            ]:
                t = resolve_deploy_target(repo_name, config_path=cfg_path, kube_repo_override=kube_repo)
                self.assertTrue(t.stages, f"{repo_name} should resolve deploy stages")
                self.assertEqual(t.stages[0]["overlay"], expected_overlay)

            t_agent = resolve_deploy_target("agent-ui", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(t_agent.tag_strategy, "commit_sha")
            t_portals = resolve_deploy_target("portals", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(t_portals.trigger_paths, ("scripts/", ".forgejo/workflows/encoder-image.yml"))

            # Fallback domain normalization (dot -> dash and TLD stripping)
            t_custom = resolve_deploy_target("custom-site.su", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(t_custom.stages[0]["overlay"], "custom-site-su/overlays/prod")
            t_another = resolve_deploy_target("another-app.ru", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(t_another.stages[0]["overlay"], "another-app/overlays/prod")

            # Multi-stage tag_prefix handling (dev- prefix on stage 0, bare tag on prod stage 1)
            t_fas = resolve_deploy_target("frontend-angular-signals", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(len(t_fas.stages), 2)
            self.assertEqual(t_fas.stages[0]["overlay"], "stats/overlays/dev")
            self.assertEqual(t_fas.stages[1]["overlay"], "stats/overlays/prod")
            rel = _sample_release(repo_name="frontend-angular-signals")
            rel = ReleaseRecord(**{**rel.__dict__, "tag": "dev-v0.138.2-22-g20fe6a42", "stages": t_fas.stages})
            self.assertEqual(stage_image_tag(rel, t_fas.stages[0]), "dev-v0.138.2-22-g20fe6a42")
            self.assertEqual(stage_image_tag(rel, t_fas.stages[1]), "v0.138.2-22-g20fe6a42")

            t_sbb = resolve_deploy_target("statsboards-backend", config_path=cfg_path, kube_repo_override=kube_repo)
            self.assertEqual(len(t_sbb.stages), 2)
            self.assertEqual(t_sbb.stages[1]["overlay"], "stats/overlays/prod")

    def test_done_lane_holds_approval_until_prod_release_deployed(self) -> None:
        from lib.dashboard import describe_lane_status
        from lib.releases import ReleaseWatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "thinker"
            _init_git_repo(repo)
            (repo / ".forgejo/workflows").mkdir(parents=True)
            (repo / ".forgejo/workflows/ci.yml").write_text("on: [push, pull_request]\n", encoding="utf-8")
            wt = root / "wt-thinker-1"
            wt.mkdir()
            fdir = wt / ".factory"
            fdir.mkdir()
            (fdir / "task.json").write_text(json.dumps({"issue_id": "thinker-1", "title": "Fix bug"}), encoding="utf-8")
            (fdir / "delivery.json").write_text(
                json.dumps(
                    {
                        "status": "delivered",
                        "remote_verified": True,
                        "merge_commit_sha": "b1cb94e062b993cb0f468d85921734c86cc5ba5e",
                    }
                ),
                encoding="utf-8",
            )
            (fdir / "closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved and verified", "wiki": "enqueued"}),
                encoding="utf-8",
            )

            ledger = FactoryLedger(root / "state.db")
            herdr = _FakeHerdr()
            watcher = ReleaseWatcher(ledger, herdr=herdr, config_path=FACTORY_CFG_DIR / "deploy-targets.json", dry_run=True)
            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=True)
            lane = ledger.create_lane(
                lane_id="thinker-1",
                issue_id="thinker-1",
                repo_root=str(repo),
                repo_name="thinker",
                worktree_path=str(wt),
                branch="factory/thinker-1",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-1",
                orch_pane=None,
                brain_pane="pane-brain",
                build_pane="pane-build",
            )
            ledger.update_lane(lane.lane_id, stage="closeout", status="RUN")
            rel = _sample_release(
                release_id="thinker-b1cb94e0",
                repo_root=str(repo),
                repo_name="thinker",
                status="deploying",
                error_summary="",
                rollout_detail="Running bump-image.sh for thinker/overlays/prod (v0.1.12)",
            )
            rel = ReleaseRecord(**{**rel.__dict__, "lane_id": lane.lane_id, "issue_id": "thinker-1"})
            _seed_release(ledger, rel)

            # Closeout completes while release is still deploying -> DONE without hq_approved or CEO wake
            updated = ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={})
            self.assertEqual(updated.stage, "done")
            self.assertEqual(updated.status, "DONE")
            self.assertFalse((fdir / "hq_approved.json").exists())
            self.assertTrue((updated.blocker_summary or "").startswith("awaiting_deploy:"))
            self.assertEqual(describe_lane_status(updated).code, "deploying")
            self.assertIsNone(ctl._build_pending_ceo_packet_for_lane(updated))

            # Cleanup tick waits peacefully while deploying (never triggers stale_done)
            waiting = ctl._process_done_cleanup(updated, agent_statuses={})
            self.assertEqual(waiting.status, "DONE")
            self.assertFalse((fdir / "hq_approved.json").exists())
            with self.assertRaises(RuntimeError):
                ctl.approve_done(lane.lane_id)

            # Once release reaches deployed, next tick auto-approves DONE & clears blocker_summary
            ledger.update_release(rel.release_id, status="deployed", completed_at=time.time())
            after = ctl._process_done_cleanup(ledger.get_lane(lane.lane_id), agent_statuses={})
            self.assertTrue((fdir / "hq_approved.json").is_file())
            hq_doc = json.loads((fdir / "hq_approved.json").read_text(encoding="utf-8"))
            self.assertEqual(hq_doc["approved_by"], "auto_done")
            self.assertIsNone(after.blocker_summary)

    def test_done_lane_superseded_and_failed_release_gates(self) -> None:
        from lib.dashboard import describe_lane_status
        from lib.releases import ReleaseWatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "government-tenders"
            _init_git_repo(repo)
            wt1 = root / "wt-1"
            wt1.mkdir()
            (wt1 / ".factory").mkdir()
            (wt1 / ".factory/delivery.json").write_text(
                json.dumps({"status": "delivered", "remote_verified": True, "merge_commit_sha": "11111111" * 5}),
                encoding="utf-8",
            )
            (wt1 / ".factory/closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved", "wiki": "enqueued"}),
                encoding="utf-8",
            )

            ledger = FactoryLedger(root / "state.db")
            herdr = _FakeHerdr()
            watcher = ReleaseWatcher(ledger, herdr=herdr, config_path=FACTORY_CFG_DIR / "deploy-targets.json", dry_run=True)
            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=True)
            lane1 = ledger.create_lane(
                lane_id="government-tenders-tenders-1",
                issue_id="tenders-1",
                repo_root=str(repo),
                repo_name="government-tenders",
                worktree_path=str(wt1),
                branch="factory/tenders-1",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-1",
                orch_pane=None,
                brain_pane="pane-b1",
                build_pane="pane-u1",
            )
            ledger.update_lane(lane1.lane_id, stage="done", status="DONE")
            r1 = _sample_release(
                release_id="government-tenders-11111111",
                repo_root=str(repo),
                repo_name="government-tenders",
                status="skipped",
                error_summary="",
                rollout_detail="Superseded by newer green release government-tenders-22222222 (22222222)",
            )
            r1 = ReleaseRecord(**{**r1.__dict__, "lane_id": lane1.lane_id, "issue_id": "tenders-1"})
            _seed_release(ledger, r1)

            r2 = _sample_release(
                release_id="government-tenders-22222222",
                repo_root=str(repo),
                repo_name="government-tenders",
                status="deploying",
                error_summary="",
                rollout_detail="Running bump-image.sh",
            )
            r2 = ReleaseRecord(**{**r2.__dict__, "lane_id": "government-tenders-tenders-2", "issue_id": "tenders-2", "commit_sha": "22222222" * 5})
            _seed_release(ledger, r2)

            # Superseded release waits while superseding release is still deploying
            res_wait = ctl._process_done_cleanup(ledger.get_lane(lane1.lane_id), agent_statuses={})
            self.assertFalse((wt1 / ".factory/hq_approved.json").exists())
            self.assertTrue((res_wait.blocker_summary or "").startswith("awaiting_deploy:"))

            # Once superseding release reaches deployed, lane1 auto-approves
            ledger.update_release(r2.release_id, status="deployed", completed_at=time.time())
            ctl._process_done_cleanup(ledger.get_lane(lane1.lane_id), agent_statuses={})
            self.assertTrue((wt1 / ".factory/hq_approved.json").is_file())

            # Failed release blocks auto-approve and surfaces deploy_failed; manual skip unblocks it
            wt2 = root / "wt-2"
            wt2.mkdir()
            (wt2 / ".factory").mkdir()
            (wt2 / ".factory/delivery.json").write_text(
                json.dumps({"status": "delivered", "remote_verified": True, "merge_commit_sha": "33333333" * 5}),
                encoding="utf-8",
            )
            (wt2 / ".factory/closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved", "wiki": "enqueued"}),
                encoding="utf-8",
            )
            lane2 = ledger.create_lane(
                lane_id="government-tenders-tenders-3",
                issue_id="tenders-3",
                repo_root=str(repo),
                repo_name="government-tenders",
                worktree_path=str(wt2),
                branch="factory/tenders-3",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-2",
                orch_pane=None,
                brain_pane="pane-b2",
                build_pane="pane-u2",
            )
            ledger.update_lane(lane2.lane_id, stage="done", status="DONE")
            r3 = _sample_release(
                release_id="government-tenders-33333333",
                repo_root=str(repo),
                repo_name="government-tenders",
                status="ci_failed",
                error_summary="CI build failed",
            )
            r3 = ReleaseRecord(**{**r3.__dict__, "lane_id": lane2.lane_id, "issue_id": "tenders-3", "commit_sha": "33333333" * 5})
            _seed_release(ledger, r3)

            res_fail = ctl._process_done_cleanup(ledger.get_lane(lane2.lane_id), agent_statuses={})
            self.assertFalse((wt2 / ".factory/hq_approved.json").exists())
            self.assertTrue((res_fail.blocker_summary or "").startswith("deploy_failed:"))
            self.assertEqual(describe_lane_status(res_fail).code, "deploy_failed")
            with self.assertRaises(RuntimeError):
                ctl.approve_done(lane2.lane_id)

            # Explicit operator skip_release unlocks lane auto-approve
            watcher.skip_release(r3.release_id, reason="operator skipped intentionally")
            ctl._process_done_cleanup(ledger.get_lane(lane2.lane_id), agent_statuses={})
            self.assertTrue((wt2 / ".factory/hq_approved.json").is_file())

            # Explicit approve_done(..., skip_deploy=True) also overrides a failed release gate
            (wt2 / ".factory/hq_approved.json").unlink()
            ledger.update_release(r3.release_id, status="deploy_failed", error_summary="bump failed")
            res_override = ctl.approve_done(lane2.lane_id, skip_deploy=True)
            self.assertTrue(res_override["approved"])
            hq_override = json.loads((wt2 / ".factory/hq_approved.json").read_text(encoding="utf-8"))
            self.assertTrue(hq_override.get("skip_deploy"))

    def test_done_lane_user_opt_out_and_skip_deploy_override(self) -> None:
        from lib.releases import ReleaseWatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "thinker"
            _init_git_repo(repo)
            wt = root / "wt-optout"
            wt.mkdir()
            (wt / ".factory").mkdir()
            (wt / ".factory/task.json").write_text(
                json.dumps({"issue_id": "thinker-9", "title": "Docs only", "user_note": "Please merge [no-deploy]"}),
                encoding="utf-8",
            )
            (wt / ".factory/delivery.json").write_text(
                json.dumps({"status": "delivered", "remote_verified": True, "merge_commit_sha": "44444444" * 5}),
                encoding="utf-8",
            )
            (wt / ".factory/closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved", "wiki": "enqueued"}),
                encoding="utf-8",
            )
            ledger = FactoryLedger(root / "state.db")
            herdr = _FakeHerdr()
            watcher = ReleaseWatcher(ledger, herdr=herdr, config_path=FACTORY_CFG_DIR / "deploy-targets.json", dry_run=True)
            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=True)
            lane = ledger.create_lane(
                lane_id="thinker-9",
                issue_id="thinker-9",
                repo_root=str(repo),
                repo_name="thinker",
                worktree_path=str(wt),
                branch="factory/thinker-9",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-9",
                orch_pane=None,
                brain_pane="pane-b9",
                build_pane="pane-u9",
            )
            ledger.update_lane(lane.lane_id, stage="closeout", status="RUN")
            ctl.process_lane(ledger.get_lane(lane.lane_id), agent_statuses={})
            self.assertTrue((wt / ".factory/hq_approved.json").is_file())

    def test_auto_remediate_skips_non_beads_repo_without_infinite_loop(self) -> None:
        from lib.releases import ReleaseWatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_repo = root / "uploader"
            _init_git_repo(app_repo)  # deliberately no .beads directory
            ledger = FactoryLedger(root / "state.db")
            herdr = _FakeHerdr()
            watcher = ReleaseWatcher(
                ledger,
                herdr=herdr,
                config_path=FACTORY_CFG_DIR / "deploy-targets.json",
                releases_config=ReleasesConfig(auto_remediate_failures=True),
                dry_run=True,
            )
            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=True)
            rel = _sample_release(
                release_id="uploader-03c3bb72",
                repo_root=str(app_repo),
                repo_name="uploader",
                status="ci_failed",
                error_summary="Post-merge CI failed: ci / build (push)",
            )
            _seed_release(ledger, rel)

            res1 = ctl._maybe_auto_remediate_failed_releases()
            self.assertEqual(len(res1), 1)
            self.assertEqual(res1[0]["action"], "skipped_no_beads")
            self.assertEqual(len(ledger.list_events(kind="release_remediation_skipped")), 1)
            self.assertEqual(len(ledger.list_events(kind="release_remediation_failed")), 0)

            # Second tick must be cooled down (no repeated skip/fail spam)
            res2 = ctl._maybe_auto_remediate_failed_releases()
            self.assertEqual(res2, [])
            self.assertEqual(len(ledger.list_events(kind="release_remediation_skipped")), 1)

    def test_commit_sha_tag_strategy_and_trigger_paths_gating(self) -> None:
        from lib.releases import ReleaseWatcher, commit_matches_trigger_paths, resolve_release_tag

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "portals"
            _init_git_repo(repo)
            (repo / ".forgejo/workflows").mkdir(parents=True)
            (repo / ".forgejo/workflows/encoder-image.yml").write_text(
                "on:\n  push:\n    paths:\n      - 'scripts/**'\n      - '.forgejo/workflows/encoder-image.yml'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add workflow"], check=True, capture_output=True)

            (repo / "docs.md").write_text("docs change\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "docs.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "docs only"], check=True, capture_output=True)
            docs_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts/Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "scripts/Dockerfile"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "update encoder"], check=True, capture_output=True)
            encoder_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            self.assertEqual(
                resolve_release_tag(repo, encoder_sha, strategy="commit_sha"),
                encoder_sha,
            )
            self.assertEqual(
                resolve_release_tag(repo, encoder_sha, strategy="commit_sha", tag_prefix="sha-"),
                f"sha-{encoder_sha}",
            )

            triggers = ("scripts/", ".forgejo/workflows/encoder-image.yml")
            self.assertFalse(commit_matches_trigger_paths(repo, docs_sha, triggers))
            self.assertTrue(commit_matches_trigger_paths(repo, encoder_sha, triggers))

            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat-enc"], check=True, capture_output=True)
            (repo / "scripts/run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "scripts/run.sh"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "encoder helper"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "merge", "--no-ff", "feat-enc", "-m", "merge encoder helper"],
                check=True,
                capture_output=True,
            )
            merge_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            self.assertTrue(commit_matches_trigger_paths(repo, merge_sha, triggers))

            ledger = FactoryLedger(root / "state.db")
            herdr = _FakeHerdr()
            watcher = ReleaseWatcher(ledger, herdr=herdr, config_path=FACTORY_CFG_DIR / "deploy-targets.json", dry_run=True)
            ctl = FactoryController(ledger=ledger, herdr=herdr, release_watcher=watcher, dry_run=True)

            rel_docs = watcher.track_release(repo, docs_sha)
            assert rel_docs is not None
            self.assertEqual(rel_docs.status, "skipped")
            self.assertEqual(rel_docs.stages, [])
            self.assertEqual(rel_docs.deploy_mode, "none")

            ledger_force = FactoryLedger(root / "state-force.db")
            watcher_force = ReleaseWatcher(
                ledger_force, herdr=herdr, config_path=FACTORY_CFG_DIR / "deploy-targets.json", dry_run=True
            )
            rel_forced = watcher_force.track_release(repo, docs_sha, force=True)
            assert rel_forced is not None
            self.assertEqual(rel_forced.status, "post_merge_ci")
            self.assertEqual(len(rel_forced.stages), 1)
            self.assertEqual(rel_forced.deploy_mode, "manual")

            rel_enc = watcher.track_release(repo, encoder_sha)
            assert rel_enc is not None
            self.assertEqual(rel_enc.status, "post_merge_ci")
            self.assertEqual(len(rel_enc.stages), 1)
            self.assertEqual(rel_enc.stages[0]["images"], ["portal-media-encoder"])

            wt_docs = root / "wt-docs"
            wt_docs.mkdir()
            (wt_docs / ".factory").mkdir()
            (wt_docs / ".factory/delivery.json").write_text(
                json.dumps({"status": "delivered", "remote_verified": True, "merge_commit_sha": docs_sha}),
                encoding="utf-8",
            )
            (wt_docs / ".factory/closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved", "wiki": "enqueued"}),
                encoding="utf-8",
            )
            lane_docs = ledger.create_lane(
                lane_id="portals-docs",
                issue_id="portals-1",
                repo_root=str(repo),
                repo_name="portals",
                worktree_path=str(wt_docs),
                branch="factory/portals-1",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-p1",
                orch_pane=None,
                brain_pane="pane-pb1",
                build_pane="pane-pu1",
            )
            ledger.update_lane(lane_docs.lane_id, stage="closeout", status="RUN")
            ctl.process_lane(ledger.get_lane(lane_docs.lane_id), agent_statuses={})
            self.assertTrue((wt_docs / ".factory/hq_approved.json").is_file())

            wt_enc = root / "wt-enc"
            wt_enc.mkdir()
            (wt_enc / ".factory").mkdir()
            (wt_enc / ".factory/delivery.json").write_text(
                json.dumps({"status": "delivered", "remote_verified": True, "merge_commit_sha": encoder_sha}),
                encoding="utf-8",
            )
            (wt_enc / ".factory/closeout.json").write_text(
                json.dumps({"status": "done", "honcho": "saved", "wiki": "enqueued"}),
                encoding="utf-8",
            )
            lane_enc = ledger.create_lane(
                lane_id="portals-enc",
                issue_id="portals-2",
                repo_root=str(repo),
                repo_name="portals",
                worktree_path=str(wt_enc),
                branch="factory/portals-2",
                base_branch="main",
                base_sha="0" * 40,
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-p2",
                orch_pane=None,
                brain_pane="pane-pb2",
                build_pane="pane-pu2",
            )
            ledger.update_lane(lane_enc.lane_id, stage="closeout", status="RUN")
            updated_enc = ctl.process_lane(ledger.get_lane(lane_enc.lane_id), agent_statuses={})
            self.assertFalse((wt_enc / ".factory/hq_approved.json").exists())
            self.assertTrue((updated_enc.blocker_summary or "").startswith("awaiting_deploy:"))


class ReleaseStallAndDoneHoldFixesTests(unittest.TestCase):
    """Regression tests for watching_autodeploy stalls, deploying timeouts, trigger_paths fetch,
    beadless sub-repo remediation routing, and local-only identical-untracked cleanup."""

    def test_watching_autodeploy_updates_outdated_pr_and_enforces_timeout(self) -> None:
        from lib.releases import MAX_AUTODEPLOY_PR_UPDATES, ReleaseWatcher

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kube = root / "kube-lvl47"
            _init_git_repo(kube)
            subprocess.run(
                ["git", "-C", str(kube), "remote", "add", "origin", "https://git.butakov.su/nevalions/kube-lvl47.git"],
                check=True,
                capture_output=True,
            )
            ov = kube / "videosemka-su/overlays/prod"
            ov.mkdir(parents=True)
            (ov / "kustomization.yaml").write_text(
                "images:\n  - name: docker.butakov.su/library/videosemka-su-frontend\n    newTag: v0.6.1-21-g9e8333d\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(kube), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube), "commit", "-m", "overlay"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kube), "branch", "-M", "master"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(kube), "update-ref", "refs/remotes/origin/master", "HEAD"],
                check=True,
                capture_output=True,
            )

            targets_cfg = root / "deploy-targets.json"
            targets_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "kube_repo": str(kube),
                        "targets": {
                            "videosemka.su": {
                                "tag_strategy": "describe",
                                "stages": [
                                    {
                                        "name": "prod-bay",
                                        "overlay": "videosemka-su/overlays/prod",
                                        "cluster": "bay",
                                        "kustomization": "videosemka-su",
                                        "namespace": "videosemka-su",
                                        "images": ["videosemka-su-frontend"],
                                        "auto_deploy": True,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            actions: list[tuple[str, int, str]] = []

            class FakeClient:
                def list_pulls(
                    self,
                    repo: str,
                    *,
                    state: str = "open",
                    limit: int = 50,
                    page: int = 1,
                    sort: str | None = None,
                ):
                    if state == "closed":
                        return []
                    return [
                        {
                            "number": 1134,
                            "title": "chore(videosemka-su): bump videosemka-su-frontend v0.6.1-22-g288ca14",
                            "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/1134",
                            "body": "auto-deploy: videosemka-su/overlays/prod docker.butakov.su/library/videosemka-su-frontend=v0.6.1-22-g288ca14",
                            "mergeable": True,
                            "merge_base": "0aa7c58469",
                            "base": {"sha": "64ec0f8083"},
                            "head": {"sha": "fb0f58b949"},
                            "created_at": "2026-12-23T12:40:35Z",
                        }
                    ]

                def update_pull_branch(self, repo: str, number: int):
                    actions.append(("update", number, ""))

                def get_pull(self, repo: str, number: int):
                    return {
                        "number": number,
                        "merged": False,
                        "title": "chore(videosemka-su): bump",
                        "body": "auto-deploy: videosemka-su/overlays/prod docker.butakov.su/library/videosemka-su-frontend=v0.6.1-22-g288ca14",
                        "head": {"sha": "ae4465086d"},
                    }

                def cancel_scheduled_merge(self, repo: str, number: int):
                    actions.append(("cancel", number, ""))
                    return True

                def merge_pull(self, repo: str, number: int, *, head_commit_id: str, merge_when_checks_succeed: bool = False, **_kw):
                    actions.append(("merge" if merge_when_checks_succeed else "merge_now", number, head_commit_id))

            ledger = FactoryLedger(root / "state.db")
            watcher = ReleaseWatcher(
                ledger,
                herdr=HerdrClient(dry_run=True),
                config_path=targets_cfg,
                releases_config=ReleasesConfig(auto_deploy_prod=True, bypass_risk_gates=True),
                kube_repo_override=kube,
                client_factory=lambda _api: FakeClient(),
                autodeploy_timeout=600.0,
                dry_run=False,
            )
            rel = ledger.create_release(
                release_id="videosemka-su-288ca149",
                lane_id="videosemka-su-portal-23r",
                issue_id="portal-23r",
                repo_root=str(root / "videosemka.su"),
                repo_name="videosemka.su",
                repo_slug="nevalions/videosemka.su",
                base_branch="master",
                commit_sha="288ca149" + "0" * 32,
                tag="v0.6.1-22-g288ca14",
                status="watching_autodeploy",
                ci_state="success",
                stages=[
                    {
                        "name": "prod-bay",
                        "overlay": "videosemka-su/overlays/prod",
                        "cluster": "bay",
                        "kustomization": "videosemka-su",
                        "namespace": "videosemka-su",
                        "images": ["videosemka-su-frontend"],
                        "auto_deploy": True,
                    }
                ],
                deploy_mode="auto_watch",
            )

            # 1. Within timeout: outdated PR is automatically updated and auto-merge re-armed (bounded).
            for _ in range(MAX_AUTODEPLOY_PR_UPDATES + 2):
                updated = watcher.tick_release(ledger.get_release(rel.release_id))
                self.assertEqual(updated.status, "watching_autodeploy")
            self.assertEqual(sum(1 for a in actions if a[0] == "update"), MAX_AUTODEPLOY_PR_UPDATES)
            self.assertEqual(sum(1 for a in actions if a[0] == "merge" and a[2] == "ae4465086d"), MAX_AUTODEPLOY_PR_UPDATES)

            # 2. Past autodeploy_timeout: even with an open PR, watching_autodeploy transitions to deploy_failed.
            with ledger._connect() as conn:
                conn.execute("UPDATE releases SET created_at = ? WHERE release_id = ?", (time.time() - 3600.0, rel.release_id))
            timed_out = watcher.tick_release(ledger.get_release(rel.release_id))
            self.assertEqual(timed_out.status, "deploy_failed")
            self.assertEqual(timed_out.kube_pr_number, 1134)
            self.assertIn("PR #1134", timed_out.error_summary or "")

            # 3. Newer deployed release supersedes an older watching_autodeploy release.
            older = ledger.create_release(
                release_id="videosemka-su-old11111",
                lane_id=None,
                issue_id=None,
                repo_root=str(root / "videosemka.su"),
                repo_name="videosemka.su",
                repo_slug="nevalions/videosemka.su",
                base_branch="master",
                commit_sha="1" * 40,
                tag="v0.6.1-21-g1111111",
                status="watching_autodeploy",
                ci_state="success",
                stages=[],
                deploy_mode="auto_watch",
            )
            with ledger._connect() as conn:
                conn.execute("UPDATE releases SET created_at = ? WHERE release_id = ?", (time.time() - 120.0, older.release_id))
            newer = ledger.create_release(
                release_id="videosemka-su-new22222",
                lane_id=None,
                issue_id=None,
                repo_root=str(root / "videosemka.su"),
                repo_name="videosemka.su",
                repo_slug="nevalions/videosemka.su",
                base_branch="master",
                commit_sha="2" * 40,
                tag="v0.6.1-23-g2222222",
                status="deployed",
                ci_state="success",
                stages=[],
                deploy_mode="auto_watch",
            )
            ledger.update_release(newer.release_id, completed_at=time.time())
            watcher._supersede_ci_failed_releases(
                [ledger.get_release(older.release_id)],
                ledger.list_releases(limit=50),
            )
            self.assertEqual(ledger.get_release(older.release_id).status, "skipped")

    def test_deploying_and_queued_deploys_enforce_timeouts(self) -> None:
        from unittest.mock import patch
        from lib.releases import QUEUED_DETAIL_PREFIX, ReleaseWatcher

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger = FactoryLedger(root / "state.db")
            watcher = ReleaseWatcher(
                ledger,
                herdr=HerdrClient(dry_run=True),
                deploying_timeout=60.0,
                deploying_queue_timeout=60.0,
                dry_run=True,
            )
            running = ledger.create_release(
                release_id="gov-running-1",
                lane_id=None,
                issue_id=None,
                repo_root=str(root / "gov"),
                repo_name="government-tenders",
                base_branch="main",
                commit_sha="a" * 40,
                tag="aaaaaaa",
                status="deploying",
                ci_state="success",
            )
            ledger.update_release(
                running.release_id,
                deploy_pid=999999,
                deploy_log_path=str(root / "running.log"),
                rollout_detail="Running bump-image.sh",
            )
            queued = ledger.create_release(
                release_id="gov-queued-2",
                lane_id=None,
                issue_id=None,
                repo_root=str(root / "gov"),
                repo_name="government-tenders",
                base_branch="main",
                commit_sha="b" * 40,
                tag="bbbbbbb",
                status="deploying",
                ci_state="success",
            )
            ledger.update_release(
                queued.release_id,
                deploy_pid=None,
                rollout_detail=f"{QUEUED_DETAIL_PREFIX}government-tenders/overlays/prod (bbbbbbb)",
            )
            with ledger._connect() as conn:
                conn.execute("UPDATE releases SET created_at = ?", (time.time() - 300.0,))

            with patch("lib.releases._pid_alive", return_value=True):
                q_after = watcher.tick_release(ledger.get_release(queued.release_id))
                r_after = watcher.tick_release(ledger.get_release(running.release_id))
            self.assertEqual(q_after.status, "deploy_failed")
            self.assertIn("Queued bump-image.sh timed out", q_after.error_summary or "")
            self.assertEqual(r_after.status, "deploy_failed")
            self.assertIsNone(r_after.deploy_pid)
            self.assertIn("bump-image.sh timed out", r_after.error_summary or "")

    def test_trigger_paths_fetches_unfetched_origin_commit_and_post_merge_ci_skips_early(self) -> None:
        from lib.releases import ReleaseWatcher, commit_matches_trigger_paths

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            origin = root / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
            seed = root / "seed"
            _init_git_repo(seed)
            subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)

            local = root / "portals"
            subprocess.run(["git", "clone", str(origin), str(local)], check=True, capture_output=True)

            # Push a docs-only commit to origin that local has NOT fetched yet (server-side squash merge).
            (seed / "docs").mkdir()
            (seed / "docs/spec.md").write_text("# spec\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "commit", "-m", "docs only"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed), "push", "origin", "main"], check=True, capture_output=True)
            docs_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

            # Without fetching, local doesn't have docs_sha yet; commit_matches_trigger_paths must fetch and return False.
            self.assertFalse(
                commit_matches_trigger_paths(
                    local, docs_sha, ["scripts/", ".forgejo/workflows/encoder-image.yml"], base_branch="main"
                )
            )

            # Even if a release somehow entered post_merge_ci with empty CI statuses, after 60s it skips cleanly.
            targets_cfg = root / "deploy-targets.json"
            targets_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "kube_repo": str(root / "kube"),
                        "targets": {
                            "portals": {
                                "tag_strategy": "describe",
                                "trigger_paths": ["scripts/", ".forgejo/workflows/encoder-image.yml"],
                                "stages": [
                                    {
                                        "name": "prod-bay",
                                        "overlay": "portal-media/overlays/prod",
                                        "cluster": "bay",
                                        "kustomization": "portal-media",
                                        "namespace": "portal-media",
                                        "images": ["portal-media-encoder"],
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            subprocess.run(
                ["git", "-C", str(local), "remote", "set-url", "origin", "https://git.butakov.su/nevalions/portals.git"],
                check=True,
                capture_output=True,
            )

            class EmptyCIClient:
                def get_commit_status(self, repo: str, sha: str):
                    return {"state": "pending", "statuses": []}

            ledger = FactoryLedger(root / "state.db")
            watcher = ReleaseWatcher(
                ledger,
                herdr=HerdrClient(dry_run=True),
                config_path=targets_cfg,
                client_factory=lambda _api: EmptyCIClient(),
                post_merge_ci_no_status_timeout=1800.0,
            )
            rel = ledger.create_release(
                release_id="portals-docs-early",
                lane_id="portals-portal-doc",
                issue_id="portal-doc",
                repo_root=str(local),
                repo_name="portals",
                repo_slug="nevalions/portals",
                base_branch="main",
                commit_sha=docs_sha,
                status="post_merge_ci",
                ci_state="pending",
                stages=[{"name": "prod-bay", "overlay": "portal-media/overlays/prod", "images": ["portal-media-encoder"]}],
                deploy_mode="manual",
            )
            with ledger._connect() as conn:
                conn.execute("UPDATE releases SET created_at = ? WHERE release_id = ?", (time.time() - 90.0, rel.release_id))
            skipped = watcher.tick_release(ledger.get_release(rel.release_id))
            self.assertEqual(skipped.status, "skipped")
            self.assertEqual(skipped.stages, [])
            self.assertIn("trigger_paths", skipped.rollout_detail or "")

    def test_beadless_subrepo_remediation_routes_to_kube_or_umbrella_and_local_only_untracked_exact_match_cleans(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            umbrella = root / "portals"
            subrepo = umbrella / "videooperator.su"
            kube = root / "kube-lvl47"
            _init_git_repo(umbrella)
            _init_git_repo(subrepo)
            _init_git_repo(kube)
            (umbrella / ".beads").mkdir()
            (umbrella / ".beads/metadata.json").write_text('{"backend":"dolt"}', encoding="utf-8")
            (kube / ".beads").mkdir()
            (kube / ".beads/metadata.json").write_text('{"backend":"dolt"}', encoding="utf-8")

            targets_cfg = root / "deploy-targets.json"
            targets_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "kube_repo": str(kube),
                        "targets": {
                            "videooperator.su": {
                                "tag_strategy": "describe",
                                "stages": [
                                    {
                                        "name": "prod-bay",
                                        "overlay": "videooperator-su/overlays/prod",
                                        "cluster": "bay",
                                        "kustomization": "videooperator-su",
                                        "namespace": "videooperator-su",
                                        "images": ["videooperator-su-frontend"],
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            ledger = FactoryLedger(root / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                dry_run=True,
            )
            ctl.releases.config_path = targets_cfg
            ctl.releases.kube_repo_override = kube

            rel_rollout = ledger.create_release(
                release_id="videooperator-su-rollout1",
                lane_id="videooperator-su-portal-1",
                issue_id="portal-1",
                repo_root=str(subrepo),
                repo_name="videooperator.su",
                base_branch="master",
                commit_sha="c" * 40,
                tag="v0.6.0-24-gccccccc",
                status="rollout_failed",
                ci_state="success",
            )
            ledger.update_release(rel_rollout.release_id, error_summary="pod CrashLoopBackOff")
            rel_ci = ledger.create_release(
                release_id="videooperator-su-ci1",
                lane_id="videooperator-su-portal-2",
                issue_id="portal-2",
                repo_root=str(subrepo),
                repo_name="videooperator.su",
                base_branch="master",
                commit_sha="d" * 40,
                status="ci_failed",
                ci_state="failure",
            )
            ledger.update_release(rel_ci.release_id, error_summary="build failed")

            created_in: list[Path] = []

            def fake_create_bead(repo_path, title, **_kw):
                created_in.append(Path(repo_path))
                return SimpleNamespace(id="auto-fix-1")

            def fake_spawn(repo_path, issue_id, **_kw):
                return SimpleNamespace(
                    lane_id=f"{Path(repo_path).name}-{issue_id}",
                    stage="plan",
                    status="RUN",
                    workspace_id="ws-fix",
                )

            with patch("lib.controller.has_onboarded_beads", side_effect=lambda p: (Path(p) / ".beads/metadata.json").is_file()), \
                 patch("lib.controller.create_bead", side_effect=fake_create_bead), \
                 patch.object(ctl, "spawn", side_effect=fake_spawn):
                res_rollout = ctl.remediate_release(rel_rollout.release_id, auto=True)
                res_ci = ctl.remediate_release(rel_ci.release_id, auto=True)

            self.assertEqual(res_rollout["action"], "spawned")
            self.assertEqual(created_in[0].resolve(), kube.resolve())
            self.assertEqual(res_ci["action"], "spawned")
            self.assertEqual(created_in[1].resolve(), umbrella.resolve())

            # Local-only worktree safety: exact byte-match untracked file on origin/main is safe; divergent is dirty.
            origin = root / "df-origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
            df = root / "dotfiles"
            _init_git_repo(df)
            subprocess.run(["git", "-C", str(df), "remote", "add", "origin", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(df), "push", "-u", "origin", "main"], check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "-C", str(df), "rev-parse", "HEAD"], text=True).strip()

            wt = root / "wt-local"
            subprocess.run(["git", "-C", str(df), "worktree", "add", "-b", "factory/local-1", str(wt), "HEAD"], check=True, capture_output=True)

            # Commit docs/design.md on main and push to origin/main; fetch in wt.
            (df / "docs").mkdir()
            (df / "docs/design.md").write_text("# exact content\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(df), "add", "docs/design.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(df), "commit", "-m", "add design"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(df), "push", "origin", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt), "fetch", "origin", "main"], check=True, capture_output=True)

            lane = ledger.create_lane(
                lane_id="dotfiles-local-1",
                issue_id="dotfiles-1",
                repo_root=str(df),
                repo_name="dotfiles",
                worktree_path=str(wt),
                branch="factory/local-1",
                base_branch="main",
                base_sha=base_sha,
                delivery_mode="local-only",
                delivery_style="local_squash",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws-l1",
                orch_pane=None,
                brain_pane="p1",
                build_pane="p2",
            )
            (wt / "docs").mkdir()
            (wt / "docs/design.md").write_text("# exact content\n", encoding="utf-8")
            safe_res = ctl._assess_local_only_worktree_safety(lane, wt=wt)
            self.assertTrue(safe_res["safe"], safe_res)

            (wt / "docs/design.md").write_text("# divergent draft\n", encoding="utf-8")
            dirty_res = ctl._assess_local_only_worktree_safety(lane, wt=wt)
            self.assertFalse(dirty_res["safe"])
            self.assertEqual(dirty_res["reason"], "dirty_worktree")


if __name__ == "__main__":
    unittest.main()
