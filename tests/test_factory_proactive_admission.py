"""Tests for Tier B1 proactive pre-spawn admission preflight checks."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

FACTORY_DIR = Path(__file__).resolve().parents[1] / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.beads import BeadIssue, get_fresh_bead_status, has_onboarded_beads  # noqa: E402
from lib.capabilities import HostCapabilities, RepoCapability  # noqa: E402
from lib.fleet import RemoteHostSnapshot  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.proactive import (  # noqa: E402
    AdmissionCheckResult,
    ProactiveCandidate,
    ProactiveConfig,
    ProactiveTickPlan,
    check_ci_onboarding_prerequisites,
    check_fresh_bead_status,
    check_host_hardware_capability,
    check_repo_readiness,
    detect_desktop_hardware_requirements,
    evaluate_proactive_tick,
    execute_proactive_plan,
    extract_open_blocking_dependencies,
    gather_proactive_candidates,
    load_proactive_config,
    probe_local_desktop_capability,
    run_pre_spawn_admission_preflight,
    save_proactive_config,
)


def _host_caps(host_name: str = "bay-claw", *, capable: bool = True) -> HostCapabilities:
    return HostCapabilities(
        host_name=host_name,
        capable=capable,
        reasons=() if capable else ("low_ram",),
        hc_reachable=True,
        tools={"agy": True, "git": True, "bd": True, "python3": True},
        free_ram_gb=12.0,
        free_disk_gb=80.0,
        cpu_count=4,
        forgejo_token_present=True,
        kube_contexts=("bay",),
        kube_watch_ready={"alerts": True, "renovate": True, "cves": True},
    )


class TestProactiveAdmissionPreflight(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def _make_repo(self, name: str, *, with_beads: bool = True) -> Path:
        repo = self.tmp_path / name
        repo.mkdir(parents=True, exist_ok=True)
        if with_beads:
            (repo / ".beads").mkdir(exist_ok=True)
        return repo

    def test_has_onboarded_beads_handles_plain_and_redirect(self) -> None:
        onboarded = self._make_repo("onboarded", with_beads=True)
        unonboarded = self._make_repo("unonboarded", with_beads=False)
        self.assertTrue(has_onboarded_beads(onboarded))
        self.assertFalse(has_onboarded_beads(unonboarded))
        self.assertFalse(has_onboarded_beads(self.tmp_path / "missing"))

        wt_ok = self._make_repo("wt-ok", with_beads=True)
        (wt_ok / ".beads" / "redirect").write_text(str(onboarded / ".beads"), encoding="utf-8")
        self.assertTrue(has_onboarded_beads(wt_ok))

        wt_broken = self._make_repo("wt-broken", with_beads=True)
        (wt_broken / ".beads" / "redirect").write_text(str(self.tmp_path / "gone" / ".beads"), encoding="utf-8")
        self.assertFalse(has_onboarded_beads(wt_broken))

    def test_repo_readiness_defers_unonboarded_and_frees_slot(self) -> None:
        ext_repo = self._make_repo("external-unonboarded", with_beads=False)
        ready_repo = self._make_repo("ready-repo", with_beads=True)
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=1)

        c_unonboarded = ProactiveCandidate(
            issue_id="ext-1",
            title="External repo task",
            priority=0,
            status="open",
            repo="external-unonboarded",
            repo_path=str(ext_repo),
            labels=("auto-factory",),
            updated_at="2026-12-20T00:00:00Z",
        )
        c_ready = ProactiveCandidate(
            issue_id="rdy-1",
            title="Onboarded repo task",
            priority=1,
            status="open",
            repo="ready-repo",
            repo_path=str(ready_repo),
            labels=("auto-factory",),
            updated_at="2026-12-20T00:00:00Z",
        )

        plan = evaluate_proactive_tick(cfg, candidates=[c_unonboarded, c_ready], lanes=[], now=1000.0)
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["rdy-1"])
        self.assertEqual(plan.proposals, ())
        self.assertEqual(len(plan.admission_deferred), 1)
        self.assertEqual(plan.admission_deferred[0]["issue_id"], "ext-1")
        self.assertEqual(plan.admission_deferred[0]["category"], "repo_not_ready")
        self.assertEqual(plan.admission_deferred[0]["reasons"], ["repo_missing_beads"])
        self.assertEqual(plan.admission_deferred[0]["triage_verdict"], "manual_decision")
        self.assertEqual(len(plan.skipped_incapable), 1)
        self.assertEqual(plan.skipped_incapable[0]["reasons"], ["repo_missing_beads"])

        ledger = FactoryLedger(db_path=self.tmp_path / "repo-defer.db")
        spawned: list[tuple[str, str]] = []
        res = execute_proactive_plan(
            plan,
            ledger=ledger,
            spawn_local_fn=lambda rp, iid: (spawned.append((rp, iid)) or {"lane_id": iid}),
            bead_status_fn=lambda _c: "open",
            now=1000.0,
        )
        self.assertEqual(spawned, [(str(ready_repo), "rdy-1")])
        self.assertEqual(len(res["admission_skipped"]), 1)
        self.assertEqual(res["admission_skipped"][0]["issue_id"], "ext-1")

        defer_events = ledger.list_events(kind="proactive_admission_deferred")
        self.assertEqual(len(defer_events), 1)
        self.assertEqual(defer_events[0].payload["category"], "repo_not_ready")
        self.assertEqual(defer_events[0].payload["reasons"], ["repo_missing_beads"])

        triages = ledger.list_proactive_triage()
        self.assertEqual(len(triages), 1)
        self.assertEqual(triages[0].issue_id, "ext-1")
        self.assertEqual(triages[0].verdict, "manual_decision")
        self.assertTrue(triages[0].meta.get("auto_admission"))
        self.assertEqual(triages[0].meta.get("admission_category"), "repo_not_ready")

        plan_next = evaluate_proactive_tick(
            cfg,
            candidates=[c_unonboarded],
            lanes=[],
            triage_records=triages,
            now=1100.0,
        )
        self.assertEqual(plan_next.spawn_actions, ())
        self.assertEqual(plan_next.admission_deferred, ())

    def test_repo_readiness_catalog_missing_path_and_remote_worker_checks(self) -> None:
        ready_repo = self._make_repo("dotfiles", with_beads=True)
        cand_ok = ProactiveCandidate(
            issue_id="dot-1",
            title="Normal task",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path=str(ready_repo),
            labels=("auto-factory",),
        )
        cand_unknown = ProactiveCandidate(
            issue_id="ext-2",
            title="Unregistered repo task",
            priority=1,
            status="open",
            repo="mystery-repo",
            repo_path=str(ready_repo),
            labels=("auto-factory",),
        )
        cand_missing_path = ProactiveCandidate(
            issue_id="mis-1",
            title="Missing dir",
            priority=1,
            status="open",
            repo="gone",
            repo_path=str(self.tmp_path / "does-not-exist"),
            labels=("auto-factory",),
        )
        cand_empty_path = ProactiveCandidate(
            issue_id="emp-1",
            title="Empty path",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="",
            labels=("auto-factory",),
        )

        self.assertTrue(check_repo_readiness(cand_ok, repo_catalog={"dotfiles": {"has_beads": True}}).admitted)

        res_not_cat = check_repo_readiness(cand_unknown, repo_catalog=["dotfiles"])
        self.assertFalse(res_not_cat.admitted)
        self.assertEqual(res_not_cat.reasons, ("repo_not_in_catalog:mystery-repo",))

        res_cat_unonboarded = check_repo_readiness(
            cand_ok,
            repo_catalog={
                "dotfiles": RepoCapability(
                    repo_name="dotfiles",
                    repo_path=str(ready_repo),
                    capable=False,
                    reasons=("missing_beads",),
                    has_beads=False,
                )
            },
        )
        self.assertFalse(res_cat_unonboarded.admitted)
        self.assertIn("missing_beads", res_cat_unonboarded.reasons)

        res_missing = check_repo_readiness(cand_missing_path, require_local_exists=True)
        self.assertFalse(res_missing.admitted)
        self.assertEqual(res_missing.reasons, ("repo_not_found",))

        res_empty = check_repo_readiness(cand_empty_path)
        self.assertFalse(res_empty.admitted)
        self.assertEqual(res_empty.reasons, ("missing_repo_path",))

        cand_remote = ProactiveCandidate(
            issue_id="rem-1",
            title="Remote task",
            priority=1,
            status="open",
            repo="archlinux/other-repo",
            repo_path="archlinux:/home/linroot/code/other-repo",
            machine="archlinux",
            labels=("auto-factory",),
        )
        res_remote = check_repo_readiness(
            cand_remote,
            target_machine="archlinux",
            worker_issue_paths={"archlinux": {("dotfiles", "dot-1"): "/home/linroot/dotfiles"}},
        )
        self.assertFalse(res_remote.admitted)
        self.assertEqual(res_remote.reasons, ("repo_not_on_target_worker:archlinux",))

    def test_detect_desktop_hardware_requirements_precision(self) -> None:
        self.assertEqual(
            detect_desktop_hardware_requirements("Fix PipeWire microphone capture on Hyprland Wayland"),
            ("hyprland", "microphone", "pipewire", "wayland"),
        )
        self.assertEqual(
            detect_desktop_hardware_requirements(
                "Audio bug",
                description="PulseAudio audio device fails with Bluetooth headset and webcam",
                labels=("requires-gpu", "gui"),
            ),
            ("audio_device", "bluetooth", "gpu", "gui", "pulseaudio", "webcam"),
        )
        self.assertEqual(
            detect_desktop_hardware_requirements("Update NVIDIA X11 driver settings"),
            ("nvidia", "x11"),
        )
        self.assertEqual(
            detect_desktop_hardware_requirements(
                "Update developer guide and HelmRelease chart",
                description="Do not sway the linter; refactor CLI status output",
                labels=("auto-factory", "docs"),
            ),
            (),
        )

        local_snap = {
            "repo_paths": [],
            "issues": [
                BeadIssue(
                    id="dot-hw",
                    title="Fix voice daemon startup",
                    description="Needs PipeWire sink and microphone access",
                    status="open",
                    priority=1,
                    repo="dotfiles",
                    repo_path="/home/linroot/dotfiles",
                )
            ],
        }
        cands = gather_proactive_candidates(local_snap, labeled_reader=lambda _p, _l: [])
        self.assertEqual(len(cands), 1)
        self.assertEqual(detect_desktop_hardware_requirements(cands[0]), ("microphone", "pipewire"))

    def test_probe_local_desktop_capability(self) -> None:
        empty_rt = self.tmp_path / "rt-empty"
        empty_rt.mkdir()
        empty_dev = self.tmp_path / "dev-empty"
        empty_dev.mkdir()
        self.assertFalse(probe_local_desktop_capability(env={}, runtime_dir=empty_rt, dev_dir=empty_dev))
        self.assertTrue(
            probe_local_desktop_capability(
                env={"WAYLAND_DISPLAY": "wayland-1"},
                runtime_dir=empty_rt,
                dev_dir=empty_dev,
            )
        )
        self.assertTrue(
            probe_local_desktop_capability(
                env={"DISPLAY": ":0"},
                runtime_dir=empty_rt,
                dev_dir=empty_dev,
            )
        )
        rt_pw = self.tmp_path / "rt-pw"
        rt_pw.mkdir()
        (rt_pw / "pipewire-0").write_text("", encoding="utf-8")
        self.assertTrue(probe_local_desktop_capability(env={}, runtime_dir=rt_pw, dev_dir=empty_dev))

    def test_hardware_routing_prefers_desktop_worker_over_headless_master_and_worker(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=2,
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            preferred_worker="worker-headless",
            host_desktop_capabilities={
                "bay-claw": False,
                "worker-headless": False,
                "archlinux": True,
            },
        )
        c_hw = ProactiveCandidate(
            issue_id="dot-pw",
            title="Fix PipeWire audio routing on Hyprland",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
            labels=("auto-factory",),
        )
        c_plain = ProactiveCandidate(
            issue_id="dot-cli",
            title="Refactor CLI argument parser",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
            labels=("auto-factory",),
        )
        worker_paths = {
            "worker-headless": {
                ("dotfiles", "dot-pw"): "worker-headless:/home/linroot/dotfiles",
                ("dotfiles", "dot-cli"): "worker-headless:/home/linroot/dotfiles",
            },
            "archlinux": {
                ("dotfiles", "dot-pw"): "archlinux:/home/linroot/dotfiles",
                ("dotfiles", "dot-cli"): "archlinux:/home/linroot/dotfiles",
            },
        }
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_hw, c_plain],
            lanes=[],
            fleet_role="master",
            online_workers=("worker-headless", "archlinux"),
            host_capabilities=_host_caps("bay-claw"),
            repo_capability_fn=lambda _c: True,
            worker_issue_paths=worker_paths,
            now=2000.0,
        )
        by_id = {c.issue_id: c.machine for c in plan.spawn_actions}
        self.assertEqual(by_id["dot-pw"], "archlinux")
        self.assertEqual(by_id["dot-cli"], "worker-headless")
        self.assertEqual(plan.admission_deferred, ())

        c_on_headless = ProactiveCandidate(
            issue_id="dot-wl",
            title="Wayland GUI scaling fix",
            priority=1,
            status="open",
            repo="worker-headless/dotfiles",
            repo_path="worker-headless:/home/linroot/dotfiles",
            machine="worker-headless",
            labels=("auto-factory",),
        )
        plan_reroute = evaluate_proactive_tick(
            cfg,
            candidates=[c_on_headless],
            lanes=[],
            fleet_role="master",
            online_workers=("worker-headless", "archlinux"),
            host_capabilities=_host_caps("bay-claw"),
            worker_issue_paths={"archlinux": {("dotfiles", "dot-wl"): "archlinux:/home/linroot/dotfiles"}},
            now=2000.0,
        )
        self.assertEqual([(c.issue_id, c.machine) for c in plan_reroute.spawn_actions], [("dot-wl", "archlinux")])

    def test_hardware_defers_when_no_desktop_host_online_and_unparks_when_worker_returns(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=2,
            master_spawn_policy="when_no_workers",
            master_max_auto_lanes=1,
            host_desktop_capabilities={
                "bay-claw": False,
                "archlinux": True,
            },
        )
        c_hw = ProactiveCandidate(
            issue_id="dot-bt",
            title="Fix Bluetooth webcam and PipeWire handoff",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            machine="",
            labels=("auto-factory",),
            updated_at="2026-12-20T01:00:00Z",
        )
        plan_offline = evaluate_proactive_tick(
            cfg,
            candidates=[c_hw],
            lanes=[],
            fleet_role="master",
            online_workers=(),
            host_capabilities=_host_caps("bay-claw"),
            repo_capability_fn=lambda _c: True,
            now=3000.0,
        )
        self.assertEqual(plan_offline.spawn_actions, ())
        self.assertEqual(len(plan_offline.admission_deferred), 1)
        self.assertEqual(plan_offline.admission_deferred[0]["category"], "desktop_hardware_required")
        self.assertIn("no_desktop_capable_host_online:", plan_offline.admission_deferred[0]["reasons"][0])

        ledger = FactoryLedger(db_path=self.tmp_path / "hw-defer.db")
        exec_res = execute_proactive_plan(
            plan_offline,
            ledger=ledger,
            spawn_local_fn=lambda _rp, _iid: {"lane_id": "should-not-run"},
            now=3000.0,
        )
        self.assertEqual(exec_res["spawned"], [])
        self.assertEqual(len(exec_res["admission_skipped"]), 1)
        triages = ledger.list_proactive_triage()
        self.assertEqual(len(triages), 1)
        self.assertEqual(triages[0].verdict, "manual_decision")
        self.assertEqual(triages[0].meta.get("admission_category"), "desktop_hardware_required")

        plan_still_offline = evaluate_proactive_tick(
            cfg,
            candidates=[c_hw],
            lanes=[],
            triage_records=triages,
            fleet_role="master",
            online_workers=(),
            host_capabilities=_host_caps("bay-claw"),
            repo_capability_fn=lambda _c: True,
            now=3100.0,
        )
        self.assertEqual(plan_still_offline.spawn_actions, ())

        plan_back_online = evaluate_proactive_tick(
            cfg,
            candidates=[c_hw],
            lanes=[],
            triage_records=triages,
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=_host_caps("bay-claw"),
            repo_capability_fn=lambda _c: True,
            worker_issue_paths={"archlinux": {("dotfiles", "dot-bt"): "archlinux:/home/linroot/dotfiles"}},
            now=3100.0,
        )
        self.assertEqual([(c.issue_id, c.machine) for c in plan_back_online.spawn_actions], [("dot-bt", "archlinux")])

    def test_hardware_refuses_overflow_from_busy_desktop_worker_to_headless_master(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            max_auto_lanes=3,
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_max_auto_lanes=1,
            host_desktop_capabilities={"bay-claw": False, "archlinux": True},
        )
        ledger = FactoryLedger(db_path=self.tmp_path / "ov-hw.db")
        busy_lane = ledger.create_lane(
            lane_id="archlinux:dotfiles-busy",
            issue_id="busy-1",
            repo_root="/home/linroot/dotfiles",
            repo_name="dotfiles",
            worktree_path="/w/busy",
            branch="factory/busy-1",
            base_branch="main",
            base_sha="a" * 40,
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=1,
            builder_model="m",
        )
        from dataclasses import replace

        busy_lane = replace(busy_lane, machine="archlinux", status="WORKING")
        c_gpu = ProactiveCandidate(
            issue_id="dot-gpu",
            title="Fix NVIDIA GPU shader cache",
            priority=1,
            status="open",
            repo="archlinux/dotfiles",
            repo_path="archlinux:/home/linroot/dotfiles",
            machine="archlinux",
            labels=("auto-factory",),
        )
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[c_gpu],
            lanes=[busy_lane],
            fleet_role="master",
            online_workers=("archlinux",),
            host_capabilities=_host_caps("bay-claw"),
            repo_capability_fn=lambda _c: True,
            local_issue_paths={("dotfiles", "dot-gpu"): "/home/linroot/dotfiles"},
            worker_issue_paths={"archlinux": {("dotfiles", "dot-gpu"): "archlinux:/home/linroot/dotfiles"}},
            now=4000.0,
        )
        self.assertEqual(plan.spawn_actions, ())
        self.assertEqual(len(plan.admission_deferred), 1)
        self.assertEqual(plan.admission_deferred[0]["category"], "desktop_hardware_required")

    def test_unknown_desktop_host_policy_allow_vs_defer(self) -> None:
        cand = ProactiveCandidate(
            issue_id="dot-gui",
            title="Fix Hyprland GUI panel",
            priority=1,
            status="open",
            repo="dotfiles",
            repo_path="/home/linroot/dotfiles",
            labels=("auto-factory",),
        )
        res_allow = check_host_hardware_capability(cand, cfg=ProactiveConfig(enabled=True, unknown_desktop_host_policy="allow"))
        self.assertTrue(res_allow.admitted)

        res_defer = check_host_hardware_capability(cand, cfg=ProactiveConfig(enabled=True, unknown_desktop_host_policy="defer"))
        self.assertFalse(res_defer.admitted)
        self.assertEqual(res_defer.category, "desktop_hardware_required")
        self.assertEqual(res_defer.reasons, ("host_desktop_capability_unknown:gui,hyprland",))

    def test_get_fresh_bead_status_and_check_fresh_bead_status(self) -> None:
        repo = self._make_repo("fresh-repo", with_beads=True)

        def fake_run_closed(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([{"id": "fr-1", "status": "closed"}]),
                stderr="",
            )

        status, err = get_fresh_bead_status(repo, "fr-1", run_fn=fake_run_closed)
        self.assertEqual((status, err), ("closed", None))

        def fake_run_error(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="lock busy")

        status_err, err_msg = get_fresh_bead_status(repo, "fr-1", run_fn=fake_run_error, sleep_fn=lambda _s: None)
        self.assertIsNone(status_err)
        self.assertIn("lock busy", err_msg or "")

        status_missing, err_missing = get_fresh_bead_status(self.tmp_path / "no-repo", "fr-1")
        self.assertIsNone(status_missing)
        self.assertEqual(err_missing, "repo_not_found")

        cand = ProactiveCandidate(
            issue_id="fr-1",
            title="Stale bead",
            priority=1,
            status="open",
            repo="fresh-repo",
            repo_path=str(repo),
            labels=("auto-factory",),
        )
        self.assertTrue(check_fresh_bead_status(cand, bead_status_fn=lambda _c: "open").admitted)
        self.assertTrue(check_fresh_bead_status(cand, bead_status_fn=lambda _c: "ready").admitted)
        self.assertTrue(check_fresh_bead_status(cand, bead_status_fn=lambda _c: (None, "timeout")).admitted)
        self.assertTrue(
            check_fresh_bead_status(
                cand,
                bead_status_fn=lambda _c: (_ for _ in ()).throw(RuntimeError("transient bd fail")),
            ).admitted
        )

        res_closed = check_fresh_bead_status(cand, bead_status_fn=lambda _c: "closed")
        self.assertFalse(res_closed.admitted)
        self.assertEqual(res_closed.category, "bead_not_open")
        self.assertEqual(res_closed.reasons, ("bead_already_resolved:closed",))
        self.assertEqual(res_closed.triage_verdict, "stale")

        res_done = check_fresh_bead_status(cand, bead_status_fn=lambda _c: {"status": "done"})
        self.assertFalse(res_done.admitted)
        self.assertEqual(res_done.triage_verdict, "stale")

        res_in_prog = check_fresh_bead_status(cand, bead_status_fn=lambda _c: "in_progress")
        self.assertFalse(res_in_prog.admitted)
        self.assertEqual(res_in_prog.reasons, ("bead_not_actionable:in_progress",))
        self.assertEqual(res_in_prog.triage_verdict, "")

    def test_execute_proactive_plan_skips_already_closed_and_in_progress_beads(self) -> None:
        repo = self._make_repo("demo", with_beads=True)
        ledger = FactoryLedger(db_path=self.tmp_path / "exec-fresh.db")

        c_closed = ProactiveCandidate(
            issue_id="demo-closed",
            title="Already fixed bug",
            priority=1,
            status="open",
            repo="demo",
            repo_path=str(repo),
            labels=("auto-factory",),
        )
        c_inprog = ProactiveCandidate(
            issue_id="demo-inprog",
            title="Already claimed task",
            priority=1,
            status="open",
            repo="demo",
            repo_path=str(repo),
            labels=("auto-factory",),
        )
        c_open = ProactiveCandidate(
            issue_id="demo-open",
            title="Real open task",
            priority=1,
            status="open",
            repo="demo",
            repo_path=str(repo),
            labels=("auto-factory",),
        )
        c_prop = ProactiveCandidate(
            issue_id="demo-prop",
            title="Needs triage",
            priority=2,
            status="open",
            repo="demo",
            repo_path=str(repo),
            labels=(),
        )

        ledger.upsert_proactive_proposal(
            dedupe_key=c_closed.dedupe_key(),
            kind="bead",
            issue_id=c_closed.issue_id,
            title=c_closed.title,
            priority=1,
            repo="demo",
            repo_path=str(repo),
            status="pending",
            now=4900.0,
        )
        ledger.open_alert(
            "[proactive] demo-closed",
            body="Pending",
            source="proactive_timeout",
            issue_id=c_closed.issue_id,
            repo="demo",
            dedupe_key=c_closed.dedupe_key(),
            now=4900.0,
        )

        plan = ProactiveTickPlan(
            execution_mode="standalone",
            active_lanes=0,
            available_slots=3,
            spawn_actions=(c_closed, c_inprog, c_open),
            proposals=(c_prop,),
        )
        live_statuses = {
            "demo-closed": "closed",
            "demo-inprog": "in_progress",
            "demo-open": "open",
        }
        spawned: list[str] = []
        notified: list[str] = []
        res = execute_proactive_plan(
            plan,
            ledger=ledger,
            spawn_local_fn=lambda _rp, iid: (spawned.append(iid) or {"lane_id": f"lane-{iid}"}),
            notify_agent_fn=lambda msg: (notified.append(msg) or True),
            bead_status_fn=lambda c: live_statuses.get(c.issue_id),
            now=5000.0,
        )

        self.assertEqual(spawned, ["demo-open"])
        self.assertEqual([s["issue_id"] for s in res["spawned"]], ["demo-open"])
        self.assertEqual([s["issue_id"] for s in res["admission_skipped"]], ["demo-closed", "demo-inprog"])

        skip_events = ledger.list_events(kind="proactive_admission_skipped")
        self.assertEqual(len(skip_events), 2)
        by_id = {ev.payload["issue_id"]: ev.payload for ev in skip_events}
        self.assertEqual(by_id["demo-closed"]["fresh_status"], "closed")
        self.assertEqual(by_id["demo-inprog"]["fresh_status"], "in_progress")

        triages = {t.issue_id: t for t in ledger.list_proactive_triage()}
        self.assertIn("demo-closed", triages)
        self.assertEqual(triages["demo-closed"].verdict, "stale")
        self.assertNotIn("demo-inprog", triages)

        self.assertEqual(ledger.list_proactive_proposals(status="pending")[0].issue_id, "demo-prop")
        self.assertEqual(ledger.list_alerts(open_only=True), [])

        self.assertEqual(len(notified), 1)
        digest_json = json.loads(notified[0].split(" ", 1)[1])
        self.assertEqual([s["issue_id"] for s in digest_json["admission_skipped"]], ["demo-closed", "demo-inprog"])

        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=2, cooldown_seconds=3600.0)
        plan_after = evaluate_proactive_tick(
            cfg,
            candidates=[c_closed, c_inprog],
            lanes=[],
            recent_events=ledger.list_events(),
            triage_records=ledger.list_proactive_triage(),
            now=5100.0,
        )
        self.assertEqual(plan_after.spawn_actions, ())

    def test_remote_bead_probe_opt_in_and_fail_open(self) -> None:
        cand = ProactiveCandidate(
            issue_id="rem-closed",
            title="Remote already closed",
            priority=1,
            status="open",
            repo="archlinux/dotfiles",
            repo_path="archlinux:/home/linroot/dotfiles",
            machine="archlinux",
            labels=("auto-factory",),
        )
        with mock.patch("lib.proactive.run_remote_factory_json", return_value={"bead": {"status": "closed"}}):
            res = check_fresh_bead_status(cand, target_machine="archlinux", allow_remote_probe=True)
            self.assertFalse(res.admitted)
            self.assertEqual(res.fresh_status, "closed")

        with mock.patch("lib.proactive.run_remote_factory_json", side_effect=RuntimeError("ssh down")):
            res_err = check_fresh_bead_status(cand, target_machine="archlinux", allow_remote_probe=True)
            self.assertTrue(res_err.admitted)

    def test_config_roundtrip_and_preflight_kill_switch(self) -> None:
        cfg_path = self.tmp_path / "proactive.json"
        cfg = ProactiveConfig(
            enabled=True,
            preflight_admission=True,
            host_desktop_capabilities={"bay-claw": False, "archlinux": True},
            unknown_desktop_host_policy="defer",
        )
        save_proactive_config(cfg, config_path=cfg_path)
        loaded = load_proactive_config(config_path=cfg_path, env={})
        self.assertTrue(loaded.preflight_admission)
        self.assertEqual(loaded.host_desktop_capabilities, {"archlinux": True, "bay-claw": False})
        self.assertEqual(loaded.unknown_desktop_host_policy, "defer")

        overridden = load_proactive_config(
            config_path=cfg_path,
            env={
                "FACTORY_PROACTIVE_PREFLIGHT_ADMISSION": "0",
                "FACTORY_PROACTIVE_UNKNOWN_DESKTOP_POLICY": "allow",
            },
        )
        self.assertFalse(overridden.preflight_admission)
        self.assertEqual(overridden.unknown_desktop_host_policy, "allow")

        unonboarded = self._make_repo("no-beads", with_beads=False)
        cand = ProactiveCandidate(
            issue_id="nb-1",
            title="PipeWire on unonboarded",
            priority=1,
            status="open",
            repo="no-beads",
            repo_path=str(unonboarded),
            labels=("auto-factory",),
        )
        disabled_cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            preflight_admission=False,
            host_desktop_capabilities={"local": False},
        )
        plan = evaluate_proactive_tick(disabled_cfg, candidates=[cand], lanes=[], now=6000.0)
        self.assertEqual([c.issue_id for c in plan.spawn_actions], ["nb-1"])

        res_direct = run_pre_spawn_admission_preflight(
            cand,
            cfg=ProactiveConfig(enabled=True, host_desktop_capabilities={"local": False}),
            bead_status_fn=lambda _c: "open",
        )
        self.assertIsInstance(res_direct, AdmissionCheckResult)
        self.assertFalse(res_direct.admitted)
        self.assertEqual(res_direct.category, "repo_not_ready")

    def test_ci_onboarding_gate_defers_unparks_and_fails_closed(self) -> None:
        repo = self._make_repo("wine-quota", with_beads=True)
        cfg = ProactiveConfig(enabled=True, mode="propose_and_labeled", max_auto_lanes=2)
        c_new_repo = ProactiveCandidate(
            issue_id="wq-1",
            title="Onboard wine-quota: add Forgejo CI workflow and Wolfi Dockerfile",
            priority=1,
            status="open",
            repo="wine-quota",
            repo_path=str(repo),
            labels=("auto-factory", "onboarding", "repo-init", "ci-gated"),
            description=(
                "Marker: repo-onboard:nevalions/wine-quota:new-repo\n"
                "Blocked-By-Repos: ci-images:ci-1, kube-lvl47:k-2\n"
                "Requires-CI-Readiness: nevalions/wine-quota\n"
            ),
            updated_at="2026-12-30T00:00:00Z",
        )
        c_upstream = ProactiveCandidate(
            issue_id="ci-1",
            title="Onboard wine-quota: add to ci-images repos.conf",
            priority=1,
            status="open",
            repo="ci-images",
            repo_path=str(self._make_repo("ci-images", with_beads=True)),
            labels=("auto-factory", "onboarding", "repo-init"),
            description="Marker: repo-onboard:nevalions/wine-quota:ci-images\n",
            updated_at="2026-12-30T00:00:00Z",
        )
        c_plain = ProactiveCandidate(
            issue_id="wq-2",
            title="Fix typo in README",
            priority=2,
            status="open",
            repo="wine-quota",
            repo_path=str(repo),
            labels=("auto-factory",),
            updated_at="2026-12-30T00:00:00Z",
        )

        self.assertEqual(
            extract_open_blocking_dependencies(c_new_repo),
            ("ci-images:ci-1", "kube-lvl47:k-2"),
        )
        self.assertEqual(
            extract_open_blocking_dependencies(c_new_repo, closed_issues={"ci-images:ci-1": "2026-12-30T01:00:00Z"}),
            ("kube-lvl47:k-2",),
        )
        self.assertTrue(check_ci_onboarding_prerequisites(c_upstream, check_live_readiness=True).admitted)
        self.assertTrue(check_ci_onboarding_prerequisites(c_plain, check_live_readiness=True).admitted)

        plan_blocked = evaluate_proactive_tick(
            cfg,
            candidates=[c_new_repo, c_upstream, c_plain],
            lanes=[],
            ci_readiness_fn=lambda _s: (_ for _ in ()).throw(AssertionError("should not probe Forgejo while upstream open")),
            now=7000.0,
        )
        self.assertEqual([c.issue_id for c in plan_blocked.spawn_actions], ["ci-1", "wq-2"])
        self.assertEqual(len(plan_blocked.admission_deferred), 1)
        self.assertEqual(plan_blocked.admission_deferred[0]["issue_id"], "wq-1")
        self.assertEqual(plan_blocked.admission_deferred[0]["category"], "ci_prerequisites_missing")
        self.assertEqual(
            plan_blocked.admission_deferred[0]["reasons"],
            ["upstream_bead_open:ci-images:ci-1", "upstream_bead_unverified:kube-lvl47:k-2"],
        )

        ledger = FactoryLedger(db_path=self.tmp_path / "ci-gate.db")
        exec_blocked = execute_proactive_plan(
            plan_blocked,
            ledger=ledger,
            spawn_local_fn=lambda _rp, iid: {"lane_id": iid},
            bead_status_fn=lambda _c: "open",
            now=7000.0,
        )
        self.assertEqual(len(exec_blocked["admission_skipped"]), 1)
        triages = ledger.list_proactive_triage()
        self.assertEqual(triages[0].meta["admission_category"], "ci_prerequisites_missing")

        closed_map = {
            "ci-images:ci-1": "2026-12-30T01:00:00Z",
            "kube-lvl47:k-2": "2026-12-30T01:05:00Z",
        }
        plan_missing_ci = evaluate_proactive_tick(
            cfg,
            candidates=[c_new_repo],
            lanes=[],
            triage_records=triages,
            closed_issues=closed_map,
            ci_readiness_fn=lambda _s: {
                "ok": True,
                "ready": False,
                "missing_secrets": ["HARBOR_PASSWORD"],
                "missing_variables": ["HARBOR_JOB_IMAGE"],
                "reason": "missing",
            },
            now=7100.0,
        )
        self.assertEqual(plan_missing_ci.spawn_actions, ())
        self.assertEqual(plan_missing_ci.admission_deferred[0]["category"], "ci_prerequisites_missing")
        self.assertEqual(
            plan_missing_ci.admission_deferred[0]["reasons"],
            ["missing_forgejo_secret:HARBOR_PASSWORD", "missing_forgejo_variable:HARBOR_JOB_IMAGE"],
        )

        res_exc = run_pre_spawn_admission_preflight(
            c_new_repo,
            cfg=cfg,
            closed_issues=closed_map,
            bead_status_fn=lambda _c: "open",
            ci_readiness_fn=lambda _s: (_ for _ in ()).throw(RuntimeError("api timeout")),
        )
        self.assertFalse(res_exc.admitted)
        self.assertEqual(res_exc.category, "ci_prerequisites_missing")
        self.assertIn("ci_readiness_check_failed:api timeout", res_exc.reasons[0])

        plan_ready = evaluate_proactive_tick(
            cfg,
            candidates=[c_new_repo],
            lanes=[],
            triage_records=triages,
            closed_issues=closed_map,
            ci_readiness_fn=lambda _s: {"ok": True, "ready": True, "missing_secrets": [], "missing_variables": []},
            now=7200.0,
        )
        self.assertEqual([c.issue_id for c in plan_ready.spawn_actions], ["wq-1"])

        spawned: list[str] = []
        exec_ready = execute_proactive_plan(
            plan_ready,
            ledger=ledger,
            spawn_local_fn=lambda _rp, iid: (spawned.append(iid) or {"lane_id": iid}),
            bead_status_fn=lambda _c: "open",
            closed_issues=closed_map,
            ci_readiness_fn=lambda _s: {"ok": True, "ready": True},
            now=7200.0,
        )
        self.assertEqual(spawned, ["wq-1"])
        self.assertEqual(exec_ready["admission_skipped"], [])

    def test_ci_onboarding_live_check_honors_repo_init_config_and_forgejo_api(self) -> None:
        repo = self._make_repo("wine-quota", with_beads=True)
        c_new_repo = ProactiveCandidate(
            issue_id="wq-1",
            title="Onboard wine-quota: add Forgejo CI workflow and Wolfi Dockerfile",
            priority=1,
            status="open",
            repo="wine-quota",
            repo_path=str(repo),
            labels=("auto-factory", "onboarding", "repo-init", "ci-gated"),
            description=(
                "Marker: repo-onboard:nevalions/wine-quota:new-repo\n"
                "Blocked-By-Repos: ci-images:ci-1\n"
                "Requires-CI-Readiness: nevalions/wine-quota\n"
            ),
            updated_at="2026-12-30T00:00:00Z",
        )
        closed_map = {"ci-images:ci-1": "2026-12-30T01:00:00Z"}
        cfg_path = self.tmp_path / "repo-init.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "ci_required_secrets": ["CUSTOM_SEC"],
                    "ci_required_variables": ["CUSTOM_VAR"],
                }
            ),
            encoding="utf-8",
        )
        seen_bases: list[str] = []

        class FakeClient:
            def __init__(self, base: str, _tok: str, **_kw: object) -> None:
                seen_bases.append(base)

            def request(self, _m: str, path: str, *, retry_404: bool = True, **_kw: object) -> object:
                assert retry_404 is False
                if "secrets" in path:
                    return [{"name": "HARBOR_USERNAME"}, {"name": "HARBOR_PASSWORD"}]
                return [
                    {"name": "HARBOR_JOB_IMAGE", "data": "img"},
                    {"name": "HARBOR_FALLBACK_IMAGE", "data": "img"},
                ]

        env_cfg = {
            "HOME": str(self.tmp_path),
            "XDG_CONFIG_HOME": str(self.tmp_path),
            "FACTORY_REPO_INIT_CONFIG": str(cfg_path),
            "FORGEJO_API": "https://forgejo.proactive.example/api/v1/",
        }
        with (
            mock.patch.dict(os.environ, env_cfg, clear=True),
            mock.patch("lib.forgejo_pr.load_forgejo_token", return_value="tok_test"),
            mock.patch("lib.forgejo_pr.ForgejoClient", side_effect=FakeClient),
        ):
            res_custom = check_ci_onboarding_prerequisites(
                c_new_repo,
                closed_issues=closed_map,
                check_live_readiness=True,
            )
        self.assertFalse(res_custom.admitted)
        self.assertEqual(res_custom.category, "ci_prerequisites_missing")
        self.assertEqual(
            res_custom.reasons,
            ("missing_forgejo_secret:CUSTOM_SEC", "missing_forgejo_variable:CUSTOM_VAR"),
        )
        self.assertEqual(seen_bases, ["https://forgejo.proactive.example/api/v1"])

        cfg_path.write_text("{malformed", encoding="utf-8")
        with mock.patch.dict(os.environ, env_cfg, clear=True):
            res_bad = check_ci_onboarding_prerequisites(
                c_new_repo,
                closed_issues=closed_map,
                check_live_readiness=True,
            )
        self.assertFalse(res_bad.admitted)
        self.assertEqual(res_bad.category, "ci_prerequisites_missing")
        self.assertEqual(res_bad.reasons, ("ci_readiness_check_failed:invalid_config",))


if __name__ == "__main__":
    unittest.main()
