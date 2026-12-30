"""Unit and integration tests for Factory reboot recovery and safe lane resume."""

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

from lib.boot_recovery import (  # noqa: E402
    DEFAULT_BOOT_NETWORK_GRACE_SECONDS,
    audit_worktree_index_lock,
    auto_recover_on_boot_enabled,
    build_reboot_recovery_prompt,
    classify_lane_for_boot_recovery,
    detect_boot_transition,
    is_in_boot_network_grace,
    resolve_boot_network_grace_seconds,
    wait_for_network_ready,
)
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import FleetConfig  # noqa: E402
from lib.ledger import FactoryLedger, LaneRecord  # noqa: E402
from lib.proactive import ProactiveConfig  # noqa: E402

PROMPTS_DIR = FACTORY_DIR / "prompts"


class _FakeHerdr:
    def __init__(self, *, inside: bool = True, shell_map: dict[str, bool] | None = None) -> None:
        self.dry_run = False
        self.inside = inside
        self.hc_binary = "hc"
        self.workspaces: list[dict] = []
        self.panes: dict[str, list[dict]] = {}
        self.agents: list[dict] = []
        self.calls: list[tuple] = []
        self.shell_map: dict[str, bool] | None = shell_map

    def is_inside_herdr(self) -> bool:
        return self.inside

    def workspace_list(self) -> list[dict]:
        return list(self.workspaces)

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        self.calls.append(("workspace_move", workspace_id, insert_index))
        return True

    def workspace_focus(self, workspace_id: str) -> None:
        self.calls.append(("workspace_focus", workspace_id))

    def workspace_create(self, label: str, cwd: str = "", focus: bool = True) -> dict:
        ws_id = f"ws-{len(self.workspaces) + 1}"
        pane_id = f"{ws_id}:p1"
        ws = {"workspace_id": ws_id, "label": label, "pane_id": pane_id}
        self.workspaces.append(ws)
        self.panes[ws_id] = [{"pane_id": pane_id}]
        self.calls.append(("workspace_create", label, cwd, focus))
        return ws

    def pane_list(self, workspace_id: str | None = None) -> list[dict]:
        if workspace_id is not None:
            return list(self.panes.get(workspace_id, []))
        out: list[dict] = []
        for plist in self.panes.values():
            out.extend(plist)
        return out

    def pane_split(self, pane_id: str, direction: str = "down", cwd: str = "", focus: bool = False) -> dict:
        new_id = f"{pane_id}:split"
        self.calls.append(("pane_split", pane_id, direction))
        return {"pane_id": new_id}

    def pane_run(self, pane_id: str, cmd: str) -> None:
        self.calls.append(("pane_run", pane_id, cmd))

    def pane_set_meta(self, *args, **kwargs) -> None:
        pass

    def workspace_set_meta(self, *args, **kwargs) -> None:
        pass

    def agent_list(self) -> list[dict]:
        return list(self.agents)

    def agent_prompt(self, target: str, text: str, wait: bool = False) -> dict:
        self.calls.append(("agent_prompt", target, text, wait))
        return {"ok": True}

    def agent_start(self, *args, **kwargs) -> dict:
        self.calls.append(("agent_start", args, kwargs))
        return {"ok": True}

    def notification_show(self, *args, **kwargs) -> None:
        self.calls.append(("notification_show", args, kwargs))

    def pane_is_shell(self, pane_id: str) -> bool:
        if self.shell_map is None:
            return False
        return self.shell_map.get(pane_id, False)


class _NoShellMethodHerdr(_FakeHerdr):
    """FakeHerdr without pane_is_shell, mirroring older mocks."""

    pane_is_shell = None  # type: ignore[assignment]


def _make_lane(
    ledger: FactoryLedger,
    *,
    lane_id: str,
    worktree_path: Path,
    stage: str = "implement",
    status: str = "RUN",
    delivery_style: str = "pr_ci",
    lane_count: int = 2,
    repair_rounds: int = 0,
    pipeline_meta: dict | None = None,
    orch_pane: str | None = None,
    brain_pane: str | None = None,
    build_pane: str | None = None,
) -> LaneRecord:
    lane = ledger.create_lane(
        lane_id=lane_id,
        issue_id=lane_id,
        repo_root=str(worktree_path.parent),
        repo_name="demo",
        worktree_path=str(worktree_path),
        branch=f"factory/{lane_id}",
        base_branch="main",
        base_sha="a" * 40,
        delivery_mode="deliver",
        delivery_style=delivery_style,
        lane_count=lane_count,
        builder_model="test-model",
    )
    updates: dict = {
        "stage": stage,
        "status": status,
        "repair_rounds": repair_rounds,
        "orch_pane": orch_pane,
        "brain_pane": brain_pane or f"{lane_id}:brain",
        "build_pane": build_pane or f"{lane_id}:build",
    }
    if pipeline_meta is not None:
        updates["pipeline_meta"] = pipeline_meta
    return ledger.update_lane(lane_id, **updates)


class TestBootRecoveryPrimitives(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="factory-reboot-prim-")
        self.base = Path(self.tmp.name)
        self.ledger = FactoryLedger(db_path=self.base / "state.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_detect_boot_transition_initial_same_and_new(self) -> None:
        changed, cur, prev = detect_boot_transition(self.ledger, current_boot_id="boot-1")
        self.assertFalse(changed)
        self.assertEqual(cur, "boot-1")
        self.assertIsNone(prev)
        self.assertIsNone(self.ledger.get_runtime_meta("last_boot_id"))

        self.ledger.set_runtime_meta("last_boot_id", "boot-1")
        changed, cur, prev = detect_boot_transition(self.ledger, current_boot_id="boot-1")
        self.assertFalse(changed)
        self.assertEqual(cur, "boot-1")
        self.assertEqual(prev, "boot-1")

        changed, cur, prev = detect_boot_transition(self.ledger, current_boot_id="boot-2")
        self.assertTrue(changed)
        self.assertEqual(cur, "boot-2")
        self.assertEqual(prev, "boot-1")

    def test_env_helpers_and_network_grace(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FACTORY_AUTO_RECOVER_ON_BOOT", None)
            os.environ.pop("FACTORY_BOOT_NETWORK_GRACE_SECONDS", None)
            self.assertTrue(auto_recover_on_boot_enabled())
            self.assertEqual(resolve_boot_network_grace_seconds(), DEFAULT_BOOT_NETWORK_GRACE_SECONDS)

        for off in ("0", "false", "OFF", "no"):
            with mock.patch.dict(os.environ, {"FACTORY_AUTO_RECOVER_ON_BOOT": off}):
                self.assertFalse(auto_recover_on_boot_enabled())

        with mock.patch.dict(os.environ, {"FACTORY_BOOT_NETWORK_GRACE_SECONDS": "-5"}):
            self.assertEqual(resolve_boot_network_grace_seconds(), 0.0)
        with mock.patch.dict(os.environ, {"FACTORY_BOOT_NETWORK_GRACE_SECONDS": "12.5"}):
            self.assertEqual(resolve_boot_network_grace_seconds(), 12.5)

        self.assertFalse(is_in_boot_network_grace(None, now_mono=100.0, grace_s=60.0))
        self.assertTrue(is_in_boot_network_grace(100.0, now_mono=159.9, grace_s=60.0))
        self.assertFalse(is_in_boot_network_grace(100.0, now_mono=160.0, grace_s=60.0))

        clock = {"t": 0.0}
        calls = {"n": 0}

        def _probe() -> bool:
            calls["n"] += 1
            return calls["n"] >= 3

        def _sleep(dt: float) -> None:
            clock["t"] += dt

        res = wait_for_network_ready(
            grace_s=10.0,
            probe_fn=_probe,
            sleep_fn=_sleep,
            now_mono=lambda: clock["t"],
            poll_interval_s=1.0,
        )
        self.assertTrue(res["ready"])
        self.assertEqual(res["attempts"], 3)
        self.assertEqual(res["elapsed_s"], 2.0)

        clock["t"] = 0.0
        timeout_res = wait_for_network_ready(
            grace_s=2.0,
            probe_fn=lambda: False,
            sleep_fn=_sleep,
            now_mono=lambda: clock["t"],
            poll_interval_s=1.0,
        )
        self.assertFalse(timeout_res["ready"])
        self.assertEqual(timeout_res["elapsed_s"], 2.0)

    def test_audit_worktree_index_lock_normal_and_linked(self) -> None:
        normal_wt = self.base / "normal"
        (normal_wt / ".git").mkdir(parents=True)
        self.assertIsNone(audit_worktree_index_lock(normal_wt))
        lock_file = normal_wt / ".git/index.lock"
        lock_file.write_text("", encoding="utf-8")
        self.assertEqual(audit_worktree_index_lock(normal_wt), str(lock_file))
        self.assertTrue(lock_file.exists())

        real_gitdir = self.base / "repo/.git/worktrees/wt1"
        real_gitdir.mkdir(parents=True)
        linked_wt = self.base / "linked"
        linked_wt.mkdir(parents=True)
        (linked_wt / ".git").write_text(f"gitdir: {real_gitdir}\n", encoding="utf-8")
        self.assertIsNone(audit_worktree_index_lock(linked_wt))
        linked_lock = real_gitdir / "index.lock"
        linked_lock.write_text("", encoding="utf-8")
        self.assertEqual(audit_worktree_index_lock(linked_wt), str(linked_lock))
        self.assertTrue(linked_lock.exists())

    def test_classify_lane_guardrails_and_stages(self) -> None:
        def _wt(name: str) -> tuple[Path, Path]:
            wt = self.base / f"wt-{name}"
            fdir = wt / ".factory"
            fdir.mkdir(parents=True, exist_ok=True)
            return wt, fdir

        # 1. non-RUN status
        wt, fdir = _wt("held-status")
        ln = _make_lane(self.ledger, lane_id="l-not-run", worktree_path=wt, status="HELD")
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")["reason"],
            "not_run",
        )

        # 2. no_auto_recover meta
        wt, fdir = _wt("no-auto")
        ln = _make_lane(self.ledger, lane_id="l-no-auto", worktree_path=wt, pipeline_meta={"no_auto_recover": True})
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")["reason"],
            "no_auto_recover",
        )

        # 3. hold meta
        wt, fdir = _wt("held-meta")
        ln = _make_lane(self.ledger, lane_id="l-held", worktree_path=wt, pipeline_meta={"hold": True})
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")["reason"],
            "held",
        )

        # 4. startup_intake_pending
        wt, fdir = _wt("intake-pending")
        ln = _make_lane(self.ledger, lane_id="l-intake-pend", worktree_path=wt, pipeline_meta={"startup_intake_pending": True})
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")["reason"],
            "startup_intake_pending",
        )

        # 5. already_recovered_this_boot
        wt, fdir = _wt("already")
        ln = _make_lane(self.ledger, lane_id="l-already", worktree_path=wt, pipeline_meta={"last_recovered_boot_id": "b2"})
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")["reason"],
            "already_recovered_this_boot",
        )

        # 6. active/blocked pane
        wt, fdir = _wt("working")
        ln = _make_lane(self.ledger, lane_id="l-working", worktree_path=wt, build_pane="p-work")
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={"p-work": "working"}, current_boot_id="b2")["reason"],
            "pane_active_or_blocked",
        )
        self.assertEqual(
            classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={"p-work": "blocked"}, current_boot_id="b2")["reason"],
            "pane_active_or_blocked",
        )

        # 7. blocking artifacts
        for art in ("blocker.json", "intake_questions.json", "operator_decision.json"):
            wt, fdir = _wt(f"art-{art}")
            (fdir / art).write_text("{}", encoding="utf-8")
            ln = _make_lane(self.ledger, lane_id=f"l-{art}", worktree_path=wt)
            res = classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")
            self.assertEqual(res["action"], "skip")
            self.assertEqual(res["reason"], "pending_human_or_blocker")

        # 8. missing worktree
        missing_wt = self.base / "does-not-exist"
        ln = _make_lane(self.ledger, lane_id="l-missing", worktree_path=missing_wt)
        res = classify_lane_for_boot_recovery(ln, fdir=missing_wt / ".factory", agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res["action"], "escalate_ceo")
        self.assertEqual(res["reason"], "missing_worktree")

        # 9. .git/index.lock
        wt, fdir = _wt("index-lock")
        (wt / ".git").mkdir(parents=True)
        (wt / ".git/index.lock").write_text("", encoding="utf-8")
        ln = _make_lane(self.ledger, lane_id="l-lock", worktree_path=wt)
        res = classify_lane_for_boot_recovery(ln, fdir=fdir, agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res["action"], "escalate_ceo")
        self.assertEqual(res["reason"], "git_index_lock")

        # 10. plan (2-pane -> brain, 3-pane -> orch)
        wt, fdir = _wt("plan")
        ln2 = _make_lane(self.ledger, lane_id="l-plan-2", worktree_path=wt, stage="plan")
        res = classify_lane_for_boot_recovery(ln2, fdir=fdir, agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res["action"], "resume")
        self.assertEqual(res["target_role"], "brain")
        ln3 = _make_lane(self.ledger, lane_id="l-plan-3", worktree_path=wt, stage="plan", orch_pane="l-plan-3:orch")
        res3 = classify_lane_for_boot_recovery(ln3, fdir=fdir, agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res3["action"], "resume")
        self.assertEqual(res3["target_role"], "orch")

        # 11. deliver ambiguous local_squash fails closed; pr_open resumes read-only
        wt, fdir = _wt("deliver-local")
        ln_del = _make_lane(self.ledger, lane_id="l-del-local", worktree_path=wt, stage="deliver", delivery_style="local_squash")
        res_del = classify_lane_for_boot_recovery(ln_del, fdir=fdir, agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res_del["action"], "escalate_ceo")
        self.assertEqual(res_del["reason"], "ambiguous_deliver_after_reboot")

        wt, fdir = _wt("deliver-pr")
        (fdir / "delivery.json").write_text(json.dumps({"status": "pr_open"}), encoding="utf-8")
        ln_pr = _make_lane(self.ledger, lane_id="l-del-pr", worktree_path=wt, stage="deliver", delivery_style="pr_ci")
        res_pr = classify_lane_for_boot_recovery(ln_pr, fdir=fdir, agent_statuses={}, current_boot_id="b2")
        self.assertEqual(res_pr["action"], "resume")
        self.assertEqual(res_pr["target_role"], "build")
        self.assertEqual(res_pr["reason"], "deliver_read_only_watch")

        # 12. closeout with existing wiki_queue receipt
        wt, fdir = _wt("closeout")
        (fdir / "wiki_delta.json").write_text(json.dumps({"receipt_id": "rcpt-42"}), encoding="utf-8")
        ln_co = _make_lane(self.ledger, lane_id="l-closeout", worktree_path=wt, stage="closeout")
        res_co = classify_lane_for_boot_recovery(
            ln_co,
            fdir=fdir,
            agent_statuses={},
            current_boot_id="b2",
            wiki_queue_receipts={"rcpt-42"},
        )
        self.assertEqual(res_co["action"], "resume")
        self.assertEqual(res_co["reason"], "closeout_already_recorded")
        self.assertIn("do NOT re-enqueue", res_co["next_action"])

        prompt = build_reboot_recovery_prompt("boot-abcdef1234", "implement", "verify tests")
        self.assertIn("boot=boot-abc", prompt)
        self.assertIn("Do NOT duplicate", prompt)


class TestControllerAndCliRebootRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="factory-reboot-ctl-")
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_recover_dry_run_makes_zero_mutations(self) -> None:
        self.ledger.set_runtime_meta("last_boot_id", "boot-old")
        self.ledger.acquire_lock("hq_rotate:ceo", "holder-old")
        self.ledger.record_event(
            "proactive_digest_dispatched",
            {"digest_id": "dig-1", "boot_id": "boot-old", "item_keys": ["k1"]},
            lane_id="",
        )
        wt = self.base / "wt-impl"
        (wt / ".factory").mkdir(parents=True)
        _make_lane(self.ledger, lane_id="lane-impl", worktree_path=wt, stage="implement", build_pane="p-build")

        herdr = _FakeHerdr()
        herdr.workspaces = [{"workspace_id": "w1", "label": "factory-hq"}]
        herdr.agents = [{"name": "ceo", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"}]
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
        )

        before_events = len(self.ledger.list_events())
        res = ctl.recover(dry_run=True, boot=True, current_boot_id="boot-new", skip_network_wait=True)
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["boot_changed"])
        self.assertEqual(len(res["stale_locks"]), 1)
        self.assertEqual(res["cleared_locks"], [])
        self.assertEqual(res["proactive_digests"]["aborted_count"], 1)
        self.assertEqual(self.ledger.get_runtime_meta("last_boot_id"), "boot-old")
        self.assertIsNone(self.ledger.get_runtime_meta("last_recovered_boot_id"))
        self.assertEqual(len(self.ledger.list_locks()), 1)
        self.assertEqual(len(self.ledger.list_events()), before_events)
        self.assertEqual([c for c in herdr.calls if c[0] == "agent_prompt"], [])

    def test_recover_boot_idempotent_resumes_once_escalates_deliver_and_reconciles_digests(self) -> None:
        self.ledger.set_runtime_meta("last_boot_id", "boot-old")
        self.ledger.acquire_lock("hq_rotate:ceo", "stale-holder")
        self.ledger.record_event(
            "proactive_digest_dispatched",
            {"digest_id": "dig-killed", "boot_id": "boot-old", "item_keys": ["kube-4w2i9"]},
            lane_id="",
        )
        wt_impl = self.base / "wt-impl"
        (wt_impl / ".factory").mkdir(parents=True)
        _make_lane(self.ledger, lane_id="dotfiles-17i", worktree_path=wt_impl, stage="implement", build_pane="p-17i-build")

        wt_del = self.base / "wt-del"
        (wt_del / ".factory").mkdir(parents=True)
        _make_lane(
            self.ledger,
            lane_id="ambig-del",
            worktree_path=wt_del,
            stage="deliver",
            delivery_style="local_squash",
            build_pane="p-del-build",
        )

        herdr = _FakeHerdr()
        herdr.workspaces = [{"workspace_id": "w1", "label": "factory-hq"}]
        herdr.panes["w1"] = [
            {"pane_id": "w1:p1", "terminal_title": "agy"},
            {"pane_id": "w1:p2", "terminal_title_stripped": "factory-ctl watch"},
            {"pane_id": "w1:p3", "terminal_title_stripped": "factory-ctl beads-watch"},
            {"pane_id": "w1:p4", "terminal_title_stripped": "factory-ctl stats --watch"},
        ]
        herdr.agents = [
            {"name": "ceo", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"},
            {"name": "build-dotfiles-17i", "pane_id": "p-17i-build", "workspace_id": "w2", "agent_status": "idle"},
        ]
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
        )

        res1 = ctl.recover(
            boot=True,
            current_boot_id="boot-new",
            network_probe_fn=lambda: True,
        )
        self.assertTrue(res1["boot_changed"])
        self.assertEqual(res1["cleared_locks"], ["hq_rotate:ceo"])
        self.assertEqual(self.ledger.list_locks(), [])
        self.assertEqual(res1["resumed_lanes"], ["dotfiles-17i"])
        self.assertEqual(res1["escalated_lanes"], ["ambig-del"])
        self.assertEqual(res1["network_wait"]["ready"], True)
        self.assertEqual(res1["proactive_digests"]["aborted_count"], 1)
        self.assertEqual(self.ledger.get_runtime_meta("last_boot_id"), "boot-new")
        self.assertEqual(self.ledger.get_runtime_meta("last_recovered_boot_id"), "boot-new")
        self.assertEqual(len(self.ledger.list_events(kind="host_boot_detected")), 1)
        self.assertEqual(len(self.ledger.list_events(kind="lane_boot_recovery")), 2)
        self.assertEqual(len(self.ledger.list_events(kind="proactive_digest_aborted")), 1)
        self.assertEqual(self.ledger.get_lane("ambig-del").status, "NEEDS_CEO")

        prompts = [c for c in herdr.calls if c[0] == "agent_prompt"]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][1], "p-17i-build")
        self.assertIn("[REBOOT RECOVERY boot=boot-new]", prompts[0][2])

        # Second call on the same boot ID is completely idempotent.
        herdr.calls.clear()
        res2 = ctl.recover(boot=True, current_boot_id="boot-new", skip_network_wait=True)
        self.assertFalse(res2["boot_changed"])
        self.assertEqual(res2["resumed_lanes"], [])
        self.assertEqual(res2["escalated_lanes"], [])
        self.assertEqual([c for c in herdr.calls if c[0] == "agent_prompt"], [])

    def test_up_if_master_and_bare_shell_pane_revival(self) -> None:
        worker_herdr = _FakeHerdr()
        worker_ctl = FactoryController(
            ledger=self.ledger,
            herdr=worker_herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            fleet_config=FleetConfig(role="worker", host_name="archlinux", master="bay-claw"),
        )
        skipped = worker_ctl.up(hq_cwd=self.base, if_master=True, focus=False)
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["reason"], "not_master")
        self.assertEqual(worker_herdr.calls, [])

        # 4-pane HQ with bare-shell beads & stats panes + decisions & deployments workspaces
        herdr = _FakeHerdr(
            shell_map={
                "w1:p3": True,
                "w1:p4": True,
                "wd:p1": True,
                "wl:p1": True,
            }
        )
        herdr.workspaces = [
            {"workspace_id": "w1", "label": "factory-hq"},
            {"workspace_id": "wd", "label": "factory-decisions"},
            {"workspace_id": "wl", "label": "factory-deployments"},
        ]
        herdr.panes["w1"] = [
            {"pane_id": "w1:p1", "terminal_title": "agy"},
            {"pane_id": "w1:p2", "terminal_title_stripped": "factory-ctl watch"},
            {"pane_id": "w1:p3", "terminal_title_stripped": "factory-ctl beads-watch"},
            {"pane_id": "w1:p4", "terminal_title_stripped": "factory-ctl stats --watch"},
        ]
        herdr.panes["wd"] = [{"pane_id": "wd:p1", "terminal_title": "zsh"}]
        herdr.panes["wl"] = [{"pane_id": "wl:p1", "terminal_title": "zsh"}]
        herdr.agents = [{"name": "ceo", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"}]

        ctl = FactoryController(
            ledger=self.ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
            fleet_config=FleetConfig(role="master", host_name="bay-claw"),
        )
        res = ctl.up(hq_cwd=self.base, focus=False)
        ran = [(c[1], c[2]) for c in herdr.calls if c[0] == "pane_run"]
        self.assertTrue(any(p == "w1:p3" and "beads-watch" in cmd for p, cmd in ran))
        self.assertTrue(any(p == "w1:p4" and "stats --watch" in cmd for p, cmd in ran))
        self.assertTrue(any(p == "wd:p1" and "decide --watch" in cmd for p, cmd in ran))
        self.assertTrue(any(p == "wl:p1" and "deployments --watch" in cmd for p, cmd in ran))
        self.assertEqual(res["decisions"]["action"], "revived")
        self.assertEqual(res["deployments"]["action"], "revived")
        self.assertEqual([c for c in herdr.calls if c[0] == "pane_split"], [])

        # Live mock panes without pane_is_shell remain untouched.
        noshell = _NoShellMethodHerdr()
        noshell.workspaces = [
            {"workspace_id": "wd", "label": "factory-decisions"},
            {"workspace_id": "wl", "label": "factory-deployments"},
        ]
        noshell.panes["wd"] = [{"pane_id": "wd:p1"}]
        noshell.panes["wl"] = [{"pane_id": "wl:p1"}]
        ctl_ns = FactoryController(ledger=self.ledger, herdr=noshell, prompts_dir=PROMPTS_DIR, dry_run=True)
        self.assertEqual(ctl_ns.up_decisions(hq_cwd=self.base, focus=False)["action"], "already_running")
        self.assertEqual(ctl_ns.up_deployments(hq_cwd=self.base, focus=False)["action"], "already_running")
        self.assertEqual([c for c in noshell.calls if c[0] == "pane_run"], [])

    def test_relayed_fleet_wake_keys_preserved_across_boot_epoch(self) -> None:
        self.ledger.record_event("fleet_ceo_wake", {"wake_key": "wk-1", "machine": "archlinux"})
        self.ledger.record_event("ceo_session_epoch", {"reason": "boot_recovery"})
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=_FakeHerdr(inside=False),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        self.assertIn("wk-1", ctl._load_relayed_fleet_wake_keys())

        # Manual session_changed still resets replay window.
        self.ledger.record_event("ceo_session_epoch", {"reason": "session_changed"})
        self.assertNotIn("wk-1", ctl._load_relayed_fleet_wake_keys())

    def test_process_all_defers_network_watchers_during_boot_grace(self) -> None:
        herdr = _FakeHerdr(inside=False)
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=herdr,
            prompts_dir=PROMPTS_DIR,
            dry_run=False,
            async_slow_watchers=True,
            proactive_config=ProactiveConfig(enabled=True),
        )
        ctl._boot_detected_mono = time.monotonic()
        with (
            mock.patch.dict(os.environ, {"FACTORY_BOOT_NETWORK_GRACE_SECONDS": "60"}),
            mock.patch.object(ctl, "_maybe_kick_git_freshness_async") as m_git,
            mock.patch.object(ctl, "_maybe_kick_kube_watch_async") as m_kube,
            mock.patch.object(ctl, "_maybe_kick_proactive_async") as m_pro,
            mock.patch.object(ctl.releases, "tick_all") as m_rel,
        ):
            ctl.process_all()
        m_git.assert_not_called()
        m_kube.assert_not_called()
        m_pro.assert_not_called()
        m_rel.assert_not_called()

    def test_cli_recover_dry_run_works_when_auto_recover_disabled(self) -> None:
        self.ledger.set_runtime_meta("last_boot_id", "boot-old")
        env = dict(os.environ)
        env["FACTORY_AUTO_RECOVER_ON_BOOT"] = "0"
        proc = subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(self.db_path), "recover", "--dry-run", "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(self.ledger.get_runtime_meta("last_boot_id"), "boot-old")


if __name__ == "__main__":
    unittest.main()
