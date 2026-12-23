from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.capabilities import (  # noqa: E402
    HostCapabilities,
    HostResources,
    format_capabilities_text,
    host_resources_from_capabilities,
    probe_drm_gpus,
    probe_host_capabilities,
    probe_host_resources,
)
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import (  # noqa: E402
    FleetConfig,
    RemoteHostSnapshot,
    _strip_heavy_payload,
    build_local_snapshot,
    deserialize_remote_snapshot,
)
from lib.ledger import FactoryLedger, LaneRecord  # noqa: E402
from lib.proactive import (  # noqa: E402
    ProactiveCandidate,
    ProactiveConfig,
    build_routing_hints,
    detect_heavy_build_requirements,
    evaluate_proactive_tick,
    execute_proactive_plan,
    gather_proactive_worker_repo_paths,
    load_proactive_config,
    rank_workers_for_heavy_build,
    save_proactive_config,
    worker_beats_local_for_heavy_build,
)


def _load_factory_ctl_module():
    ctl_path = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
    loader = importlib.machinery.SourceFileLoader("factory_ctl_build_routing_test", str(ctl_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_caps(
    host_name: str,
    *,
    cpu_count: int = 4,
    free_ram_gb: float = 9.2,
    free_disk_gb: float = 20.9,
    docker_daemon_ok: bool = True,
    docker_registry_auth: bool = True,
    gpu_vendors: tuple[str, ...] = ("intel",),
    intel_qsv_capable: bool = True,
    nvidia_gpu: bool = False,
) -> HostCapabilities:
    return HostCapabilities(
        host_name=host_name,
        capable=True,
        reasons=(),
        hc_reachable=True,
        tools={"git": True, "bd": True, "docker": docker_daemon_ok},
        free_ram_gb=free_ram_gb,
        free_disk_gb=free_disk_gb,
        cpu_count=cpu_count,
        forgejo_token_present=True,
        kube_contexts=("bay", "vas"),
        kube_watch_ready={"alerts": True, "renovate": True, "cves": True},
        docker_daemon_ok=docker_daemon_ok,
        docker_registry_auth=docker_registry_auth,
        gpu_vendors=gpu_vendors,
        intel_qsv_capable=intel_qsv_capable,
        nvidia_gpu=nvidia_gpu,
    )


def _make_lane(
    lane_id: str,
    issue_id: str,
    repo_name: str = "kube-lvl47",
    *,
    status: str = "IMPLEMENT",
    machine: str = "",
) -> LaneRecord:
    return LaneRecord(
        lane_id=lane_id,
        issue_id=issue_id,
        repo_root=f"/home/linroot/code/{repo_name}",
        repo_name=repo_name,
        worktree_path=f"/tmp/wt/{lane_id}",
        branch=f"factory/{lane_id}",
        base_branch="master",
        base_sha="abc123",
        delivery_mode="deliver",
        delivery_style="pr_ci",
        lane_count=2,
        builder_model="gemini-helium-high",
        workspace_id=None,
        orch_pane=None,
        brain_pane=None,
        build_pane=None,
        pi_run_id=None,
        stage="implement",
        status=status,
        repair_rounds=0,
        finding_counts={},
        ceo_wakes=0,
        human_escalations=0,
        jev_overrides=0,
        first_pass_accept=None,
        last_candidate_sha=None,
        last_ceo_wake_key=None,
        blocker_summary=None,
        created_at=100.0,
        updated_at=100.0,
        completed_at=None,
        machine=machine,
    )


class TestCapabilitiesAndDrmProbing(unittest.TestCase):
    def test_probe_drm_gpus_intel_vs_nvidia_vs_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intel_drm = root / "intel"
            (intel_drm / "renderD128" / "device").mkdir(parents=True)
            (intel_drm / "renderD128" / "device" / "vendor").write_text("0x8086\n", encoding="utf-8")
            (intel_drm / "renderD128" / "device" / "device").write_text("0xa788\n", encoding="utf-8")
            intel = probe_drm_gpus(intel_drm)
            self.assertEqual(intel["gpu_vendors"], ["intel"])
            self.assertTrue(intel["intel_qsv_capable"])
            self.assertFalse(intel["nvidia_gpu"])

            nvidia_drm = root / "nvidia"
            (nvidia_drm / "renderD128" / "device").mkdir(parents=True)
            (nvidia_drm / "renderD128" / "device" / "vendor").write_text("0x10de\n", encoding="utf-8")
            (nvidia_drm / "renderD128" / "device" / "device").write_text("0x1e04\n", encoding="utf-8")
            nvidia = probe_drm_gpus(nvidia_drm)
            self.assertEqual(nvidia["gpu_vendors"], ["nvidia"])
            self.assertFalse(nvidia["intel_qsv_capable"])
            self.assertTrue(nvidia["nvidia_gpu"])

            missing = probe_drm_gpus(root / "absent")
            self.assertEqual(missing["render_nodes"], [])
            self.assertEqual(missing["gpu_vendors"], [])
            self.assertFalse(missing["intel_qsv_capable"])
            self.assertFalse(missing["nvidia_gpu"])

    def test_host_resources_round_trip_and_format_capabilities_gpu_token(self) -> None:
        res = probe_host_resources(
            cpu_count_fn=lambda: 16,
            ram_gb_fn=lambda: 54.3,
            disk_gb_fn=lambda _p: 26.0,
            drm_probe_fn=lambda: {"gpu_vendors": ["nvidia"], "intel_qsv_capable": False, "nvidia_gpu": True},
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
        )
        raw = res.to_dict()
        restored = HostResources.from_dict(raw)
        self.assertEqual(restored, res)
        self.assertIsNone(HostResources.from_dict({}))
        self.assertIsNone(HostResources.from_dict(None))
        malformed = HostResources.from_dict(
            {"cpu_count": 8, "gpu_vendors": [], "intel_qsv_capable": "false", "nvidia_gpu": "false"}
        )
        assert malformed is not None
        self.assertFalse(malformed.intel_qsv_capable)
        self.assertFalse(malformed.nvidia_gpu)

        caps = probe_host_capabilities(
            host_name="archlinux",
            which_fn=lambda _tool: "/usr/bin/tool",
            hc_probe_fn=lambda _hc: True,
            ram_gb_fn=lambda: 54.3,
            disk_gb_fn=lambda _p: 26.0,
            kube_contexts_fn=lambda: ["bay"],
            docker_probe_fn=lambda: True,
            docker_registry_auth_fn=lambda: True,
            honcho_key_fn=lambda: True,
            honcho_plugin_fn=lambda: True,
            semgrep_socks_probe_fn=lambda: True,
            sops_age_key_fn=lambda: False,
            agy_version_fn=lambda: "1.6.0",
            drm_probe_fn=lambda: {"gpu_vendors": ["nvidia"], "intel_qsv_capable": False, "nvidia_gpu": True},
        )
        self.assertEqual(caps.gpu_vendors, ("nvidia",))
        self.assertFalse(caps.intel_qsv_capable)
        self.assertTrue(caps.nvidia_gpu)
        self.assertEqual(host_resources_from_capabilities(caps).cpu_count, caps.cpu_count)
        self.assertIn("gpu=nvidia", format_capabilities_text(caps, []))

        intel_caps = _make_caps("bay-claw", gpu_vendors=("intel",), intel_qsv_capable=True, nvidia_gpu=False)
        self.assertIn("gpu=intel(qsv)", format_capabilities_text(intel_caps, []))


class TestFleetHostResourcesPropagation(unittest.TestCase):
    def test_snapshot_propagates_and_core_cache_preserves_host_resources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(Path(tmp) / "factory.sqlite")
            cfg = FleetConfig(role="worker", host_name="archlinux")
            hr = {
                "cpu_count": 16,
                "free_ram_gb": 54.3,
                "free_disk_gb": 26.0,
                "docker_daemon_ok": True,
                "docker_registry_auth": True,
                "gpu_vendors": ["nvidia"],
                "intel_qsv_capable": False,
                "nvidia_gpu": True,
            }
            payload = build_local_snapshot(
                ledger,
                cfg=cfg,
                include_beads=False,
                include_tokens=False,
                include_skills=False,
                host_resources=hr,
            )
            self.assertEqual(payload["host_resources"], hr)
            stripped = _strip_heavy_payload(payload)
            self.assertEqual(stripped["host_resources"], hr)

            snap = deserialize_remote_snapshot("archlinux", payload)
            self.assertEqual(snap.host_resources, hr)
            self.assertEqual(snap.summary_dict()["host_resources"], hr)


class TestHeavyBuildDetectionAndConfig(unittest.TestCase):
    def test_detection_profiles_precedence_and_negative_cases(self) -> None:
        ffmpeg_req = detect_heavy_build_requirements(
            "Rebuild docker/ffmpeg-qsv with updated media-driver",
            repo="kube-lvl47",
        )
        assert ffmpeg_req is not None
        self.assertEqual(ffmpeg_req.profile, "ffmpeg-qsv")
        self.assertTrue(ffmpeg_req.require_docker)
        self.assertTrue(ffmpeg_req.require_harbor_auth)
        self.assertTrue(ffmpeg_req.requires_intel_qsv_smoke)
        self.assertEqual(ffmpeg_req.hardware_smoke_host, "bay-claw")

        vpl_req = detect_heavy_build_requirements("Bump vpl-gpu-rt base", repo="kube-lvl47")
        assert vpl_req is not None
        self.assertEqual(vpl_req.profile, "ffmpeg-qsv")

        explicit_req = detect_heavy_build_requirements(
            "Build ffmpeg-qsv",
            repo="kube-lvl47",
            labels=("build-host:custom-box",),
        )
        assert explicit_req is not None
        self.assertEqual(explicit_req.profile, "explicit-build-host")
        self.assertEqual(explicit_req.prefer_hosts, ("custom-box",))
        self.assertTrue(explicit_req.requires_intel_qsv_smoke)

        wolfi_req = detect_heavy_build_requirements(
            "Update Dockerfile.wolfi for native tool",
            repo="ci-images",
        )
        assert wolfi_req is not None
        self.assertEqual(wolfi_req.profile, "heavy-native-build")

        wolfi_cmake = detect_heavy_build_requirements(
            "Compile wolfi package with cmake",
            repo="ci-images",
        )
        assert wolfi_cmake is not None
        self.assertEqual(wolfi_cmake.profile, "heavy-native-build")

        label_req = detect_heavy_build_requirements("Rebuild image", labels=("heavy-build",))
        assert label_req is not None
        self.assertEqual(label_req.profile, "heavy-native-build")

        custom_rules = [
            {
                "name": "kube-ffmpeg-strict",
                "repos": ["kube-lvl47"],
                "patterns": ["[unclosed-regex", "ffmpeg-qsv"],
                "prefer_hosts": ["archlinux"],
                "min_cpu": 12,
                "fallback_to_master": False,
                "hints": {"custom_note": "strict"},
            }
        ]
        custom_req = detect_heavy_build_requirements(
            "Rebuild ffmpeg-qsv",
            repo="kube-lvl47",
            build_node_rules=custom_rules,
        )
        assert custom_req is not None
        self.assertEqual(custom_req.profile, "custom-rule")
        self.assertEqual(custom_req.rule_name, "kube-ffmpeg-strict")
        self.assertEqual(custom_req.prefer_hosts, ("archlinux",))
        self.assertEqual(custom_req.min_cpu, 12)
        self.assertFalse(custom_req.fallback_to_master)
        self.assertEqual(custom_req.extra_hints, {"custom_note": "strict"})

        self.assertIsNone(detect_heavy_build_requirements("Bump nginx Helm chart to 4.11.0", repo="kube-lvl47"))
        self.assertIsNone(detect_heavy_build_requirements("Renovate: update ghcr.io/foo/bar tag", repo="kube-lvl47"))
        self.assertIsNone(detect_heavy_build_requirements("Fix typo in docs/README.md", repo="dotfiles"))
        self.assertIsNone(detect_heavy_build_requirements("Refactor pure Python helper", repo="dotfiles"))

    def test_proactive_config_env_override_and_init_preserves_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "proactive.json"
            rules = (
                {
                    "name": "ci-heavy",
                    "repos": ["ci-images"],
                    "patterns": ["ffmpeg"],
                    "labels": ["heavy-build"],
                    "prefer_hosts": ["archlinux"],
                    "min_cpu": 12,
                    "min_free_ram_gb": 24.0,
                    "min_free_disk_gb": 20.0,
                    "require_docker": True,
                    "require_harbor_auth": False,
                    "prevent_master_steal": True,
                    "fallback_to_master": False,
                    "requires_intel_qsv_smoke": False,
                    "hardware_smoke_host": "",
                    "hints": {},
                },
            )
            save_proactive_config(
                ProactiveConfig(
                    enabled=True,
                    heavy_build_routing=True,
                    build_node_rules=rules,
                    host_desktop_capabilities={"bay-claw": True},
                    unknown_desktop_host_policy="defer",
                ),
                config_path=cfg_path,
            )
            loaded = load_proactive_config(config_path=cfg_path, env={})
            self.assertTrue(loaded.heavy_build_routing)
            self.assertEqual(loaded.build_node_rules[0]["name"], "ci-heavy")
            disabled = load_proactive_config(
                config_path=cfg_path,
                env={"FACTORY_PROACTIVE_HEAVY_BUILD_ROUTING": "0"},
            )
            self.assertFalse(disabled.heavy_build_routing)

            ctl_mod = _load_factory_ctl_module()
            parser = ctl_mod.build_parser()
            args = parser.parse_args(["proactive", "init", "--config", str(cfg_path), "--max-auto-lanes", "4"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ctl_mod.cmd_proactive(args)
            self.assertEqual(rc, 0)
            saved = json.loads(buf.getvalue())["config"]
            self.assertEqual(saved["max_auto_lanes"], 4)
            self.assertTrue(saved["heavy_build_routing"])
            self.assertEqual(saved["build_node_rules"][0]["name"], "ci-heavy")
            self.assertEqual(saved["host_desktop_capabilities"], {"bay-claw": True})
            self.assertEqual(saved["unknown_desktop_host_policy"], "defer")


class TestProactiveHeavyBuildRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.bay_res = HostResources(
            cpu_count=4,
            free_ram_gb=9.2,
            free_disk_gb=20.9,
            docker_daemon_ok=True,
            docker_registry_auth=True,
            gpu_vendors=("intel",),
            intel_qsv_capable=True,
            nvidia_gpu=False,
        )
        self.arch_res = HostResources(
            cpu_count=16,
            free_ram_gb=54.3,
            free_disk_gb=26.0,
            docker_daemon_ok=True,
            docker_registry_auth=True,
            gpu_vendors=("nvidia",),
            intel_qsv_capable=False,
            nvidia_gpu=True,
        )
        self.weak_res = HostResources(
            cpu_count=2,
            free_ram_gb=6.0,
            free_disk_gb=30.0,
            docker_daemon_ok=True,
            docker_registry_auth=True,
        )

    def test_heavy_build_not_stolen_by_master_always_and_uses_worker_repo_paths(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            preferred_worker="weak-worker",
            master_max_auto_lanes=2,
            worker_auto_lanes={"archlinux": 2, "weak-worker": 2},
            preflight_admission=True,
        )
        cand = ProactiveCandidate(
            issue_id="kube-ffmpeg1",
            title="Rebuild docker/ffmpeg-qsv with media-driver 25.1",
            priority=1,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            labels=("auto-factory",),
        )
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            fleet_role="master",
            online_workers=["weak-worker", "archlinux"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-ffmpeg1"): "/home/linroot/code/kube-lvl47"},
            worker_issue_paths={},
            worker_repo_paths={"archlinux": {"kube-lvl47": "/home/arch/code/kube-lvl47"}, "weak-worker": {"kube-lvl47": "/home/weak/code/kube-lvl47"}},
            worker_resources={"archlinux": self.arch_res, "weak-worker": self.weak_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(plan.spawn_actions), 1)
        chosen = plan.spawn_actions[0]
        self.assertEqual(chosen.machine, "archlinux")
        self.assertEqual(chosen.repo_path, "/home/arch/code/kube-lvl47")
        self.assertEqual(len(plan.routing_decisions), 1)
        self.assertEqual(plan.routing_decisions[0]["target_host"], "archlinux")
        self.assertFalse(plan.routing_decisions[0]["fallback_used"])

        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(Path(tmp) / "factory.sqlite")
            remote_calls: list[tuple[str, str, str]] = []
            res = execute_proactive_plan(
                plan,
                ledger=ledger,
                spawn_local_fn=lambda _r, _i: {"lane_id": "local"},
                spawn_remote_fn=lambda m, r, i: (remote_calls.append((m, r, i)) or {"lane_id": f"r-{i}"}),
                cfg=cfg,
                now=1000.0,
            )
            self.assertEqual(remote_calls, [("archlinux", "/home/arch/code/kube-lvl47", "kube-ffmpeg1")])
            self.assertEqual(len(res["spawned"]), 1)
            events = ledger.list_events(kind="proactive_spawn")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["routing_decision"]["target_host"], "archlinux")

    def test_non_heavy_bead_preserves_preferred_worker(self) -> None:
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            preferred_worker="weak-worker",
            worker_auto_lanes={"archlinux": 2, "weak-worker": 2},
            preflight_admission=False,
        )
        cand = ProactiveCandidate(
            issue_id="kube-docs1",
            title="Update README notes",
            priority=2,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            labels=("auto-factory",),
        )
        plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            fleet_role="master",
            online_workers=["archlinux", "weak-worker"],
            worker_issue_paths={
                "weak-worker": {("kube-lvl47", "kube-docs1"): "/home/weak/code/kube-lvl47"},
                "archlinux": {("kube-lvl47", "kube-docs1"): "/home/arch/code/kube-lvl47"},
            },
            worker_resources={"archlinux": self.arch_res, "weak-worker": self.weak_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(plan.spawn_actions[0].machine, "weak-worker")
        self.assertEqual(plan.routing_decisions, ())

    def test_skips_worker_without_docker_and_falls_back_when_offline_or_full(self) -> None:
        no_docker_res = HostResources(
            cpu_count=32,
            free_ram_gb=64.0,
            free_disk_gb=100.0,
            docker_daemon_ok=False,
            docker_registry_auth=True,
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_auto_lanes={"archlinux": 1, "no-docker": 2},
            preflight_admission=False,
        )
        cand = ProactiveCandidate(
            issue_id="kube-ff2",
            title="Rebuild ffmpeg-qsv image",
            priority=1,
            status="open",
            repo="kube-lvl47",
            repo_path="/home/linroot/code/kube-lvl47",
            labels=("auto-factory",),
        )
        heavy_req = detect_heavy_build_requirements(cand)
        assert heavy_req is not None
        ranked = rank_workers_for_heavy_build(
            ["no-docker", "archlinux"],
            heavy_req=heavy_req,
            worker_resources={"no-docker": no_docker_res, "archlinux": self.arch_res},
        )
        self.assertEqual(ranked, ("archlinux", "no-docker"))
        self.assertFalse(
            worker_beats_local_for_heavy_build(
                "no-docker",
                heavy_req=heavy_req,
                worker_res=no_docker_res,
                local_res=self.bay_res,
            )
        )

        busy_lane = _make_lane("arch-busy", "kube-other", machine="archlinux")
        fallback_plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[busy_lane],
            fleet_role="master",
            online_workers=["no-docker", "archlinux"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-ff2"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={"no-docker": {"kube-lvl47": "/nd/kube"}, "archlinux": {"kube-lvl47": "/arch/kube"}},
            worker_resources={"no-docker": no_docker_res, "archlinux": self.arch_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(fallback_plan.spawn_actions), 1)
        self.assertEqual(fallback_plan.spawn_actions[0].machine, "")
        self.assertTrue(fallback_plan.routing_decisions[0]["fallback_used"])

        strict_cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_auto_lanes={"archlinux": 1},
            preflight_admission=False,
            build_node_rules=(
                {
                    "name": "strict-ffmpeg",
                    "repos": ["kube-lvl47"],
                    "patterns": ["ffmpeg-qsv"],
                    "fallback_to_master": False,
                },
            ),
        )
        strict_plan = evaluate_proactive_tick(
            strict_cfg,
            candidates=[cand],
            lanes=[busy_lane],
            fleet_role="master",
            online_workers=["archlinux"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-ff2"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={"archlinux": {"kube-lvl47": "/arch/kube"}},
            worker_resources={"archlinux": self.arch_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(strict_plan.spawn_actions, ())
        self.assertTrue(
            any("heavy_build_worker_unavailable" in e.get("reasons", []) for e in strict_plan.skipped_incapable)
        )

    def test_reroutes_away_from_dockerless_worker_candidate(self) -> None:
        no_docker_res = HostResources(
            cpu_count=32,
            free_ram_gb=64.0,
            free_disk_gb=100.0,
            docker_daemon_ok=False,
            docker_registry_auth=True,
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_auto_lanes={"no-docker": 2},
            preflight_admission=False,
        )
        cand = ProactiveCandidate(
            issue_id="kube-nd1",
            title="Rebuild ffmpeg-qsv image",
            priority=1,
            status="open",
            repo="no-docker/kube-lvl47",
            repo_path="/nd/kube-lvl47",
            machine="no-docker",
            labels=("auto-factory",),
        )
        fallback_plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            fleet_role="master",
            online_workers=["no-docker"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-nd1"): "/home/linroot/code/kube-lvl47"},
            worker_resources={"no-docker": no_docker_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(fallback_plan.spawn_actions), 1)
        self.assertEqual(fallback_plan.spawn_actions[0].machine, "")
        self.assertTrue(fallback_plan.routing_decisions[0]["fallback_used"])
        self.assertEqual(fallback_plan.routing_decisions[0]["fallback_reason"], "candidate_worker_missing_docker")

        skip_plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            fleet_role="master",
            online_workers=["no-docker"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={},
            worker_resources={"no-docker": no_docker_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(skip_plan.spawn_actions, ())
        self.assertTrue(
            any("heavy_build_worker_missing_docker" in e.get("reasons", []) for e in skip_plan.skipped_incapable)
        )

    def test_gather_proactive_worker_repo_paths(self) -> None:
        snaps = [
            RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                beads_snapshot={
                    "repo_paths": ["/home/arch/code/kube-lvl47"],
                    "issues": [{"repo": "dotfiles", "repo_path": "/home/arch/dotfiles"}],
                },
            ),
            RemoteHostSnapshot(
                machine="offline-box",
                state="unreachable",
                ok=False,
                role="worker",
                beads_snapshot={"repo_paths": ["/home/off/code/kube-lvl47"]},
            ),
        ]
        paths = gather_proactive_worker_repo_paths(snaps)
        self.assertEqual(
            paths,
            {
                "archlinux": {
                    "kube-lvl47": "/home/arch/code/kube-lvl47",
                    "dotfiles": "/home/arch/dotfiles",
                }
            },
        )

    def test_gather_proactive_worker_repo_paths_unwraps_deserialized_snapshot(self) -> None:
        payload = {
            "role": "worker",
            "host": "archlinux",
            "beads_snapshot": {
                "repo_paths": ["/home/linroot/code/kube-lvl47"],
                "issues": [
                    {
                        "id": "dot-1",
                        "title": "Fix config",
                        "status": "open",
                        "repo": "dotfiles",
                        "repo_path": "/home/linroot/dotfiles",
                    }
                ],
            },
            "host_resources": {
                "cpu_count": 16,
                "free_ram_gb": 54.0,
                "free_disk_gb": 26.0,
                "docker_daemon_ok": True,
                "docker_registry_auth": True,
                "gpu_vendors": ["nvidia"],
                "intel_qsv_capable": False,
                "nvidia_gpu": True,
            },
        }
        snap = deserialize_remote_snapshot("archlinux", payload)
        self.assertEqual(
            gather_proactive_worker_repo_paths([snap]),
            {
                "archlinux": {
                    "kube-lvl47": "/home/linroot/code/kube-lvl47",
                    "dotfiles": "/home/linroot/dotfiles",
                }
            },
        )
        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "kube-lvl47"
            repo.mkdir()
            ctl = FactoryController(
                ledger=FactoryLedger(root / "factory.sqlite"),
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
                proactive_config=ProactiveConfig(enabled=True, master_spawn_policy="always"),
                dry_run=False,
            )
            fake_policy = mock.MagicMock(
                repo_name="kube-lvl47",
                repo_root=str(repo),
                default_branch="master",
                delivery_style="pr_ci",
            )
            with mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy):
                resolved = ctl.resolve_spawn_build_host(
                    repo,
                    "kube-ff-deser",
                    title="Rebuild docker/ffmpeg-qsv",
                    remote_snapshots=[snap],
                    local_resources=self.bay_res,
                )
                self.assertEqual(resolved["route"], "remote")
                self.assertEqual(resolved["target_machine"], "archlinux")
                self.assertEqual(resolved["remote_repo_path"], "/home/linroot/code/kube-lvl47")

                same_host = ctl.resolve_spawn_build_host(
                    repo,
                    "kube-same-host",
                    title="Rebuild docker/ffmpeg-qsv",
                    build_host="BAY-CLAW",
                    remote_snapshots=[snap],
                    local_resources=self.bay_res,
                )
                self.assertEqual(same_host["route"], "local")

            buf = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[snap]),
                mock.patch("lib.controller.probe_host_resources", return_value=self.bay_res),
                mock.patch.object(ctl_mod, "run_remote_factory_json", return_value={"lane_id": "kube-lvl47-deser"}) as mock_remote,
                mock.patch.dict(os.environ, {"FACTORY_REMOTE_EXEC": ""}, clear=False),
                contextlib.redirect_stdout(buf),
            ):
                rc = ctl_mod.cmd_spawn(
                    parser.parse_args(["spawn", "--repo", str(repo), "kube-ff-deser", "--title", "Rebuild docker/ffmpeg-qsv", "--no-focus"])
                )
            self.assertEqual(rc, 0)
            forwarded_argv = mock_remote.call_args.args[1]
            self.assertEqual(forwarded_argv[forwarded_argv.index("--repo") + 1], "/home/linroot/code/kube-lvl47")

    def test_full_or_disqualified_top_worker_spills_over_before_master_fallback(self) -> None:
        builder2_res = HostResources(
            cpu_count=8,
            free_ram_gb=32.0,
            free_disk_gb=40.0,
            docker_daemon_ok=True,
            docker_registry_auth=True,
        )
        cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_auto_lanes={"archlinux": 1, "builder-2": 2},
            preflight_admission=False,
        )
        cand = ProactiveCandidate(
            issue_id="kube-spill1",
            title="Rebuild ffmpeg-qsv image",
            priority=1,
            status="open",
            repo="archlinux/kube-lvl47",
            repo_path="/home/arch/code/kube-lvl47",
            machine="archlinux",
            labels=("auto-factory",),
        )
        busy_arch = _make_lane("arch-busy", "kube-other", machine="archlinux")
        spill_plan = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[busy_arch],
            fleet_role="master",
            online_workers=["archlinux", "builder-2"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-spill1"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={
                "archlinux": {"kube-lvl47": "/home/arch/code/kube-lvl47"},
                "builder-2": {"kube-lvl47": "/home/b2/code/kube-lvl47"},
            },
            worker_resources={"archlinux": self.arch_res, "builder-2": builder2_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(spill_plan.spawn_actions), 1)
        self.assertEqual(spill_plan.spawn_actions[0].machine, "builder-2")
        self.assertEqual(spill_plan.spawn_actions[0].repo_path, "/home/b2/code/kube-lvl47")
        self.assertFalse(spill_plan.routing_decisions[0]["fallback_used"])

        no_docker_arch = HostResources(
            cpu_count=16,
            free_ram_gb=54.3,
            free_disk_gb=26.0,
            docker_daemon_ok=False,
            docker_registry_auth=True,
        )
        nodocker_spill = evaluate_proactive_tick(
            cfg,
            candidates=[cand],
            lanes=[],
            fleet_role="master",
            online_workers=["archlinux", "builder-2"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-spill1"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={
                "archlinux": {"kube-lvl47": "/home/arch/code/kube-lvl47"},
                "builder-2": {"kube-lvl47": "/home/b2/code/kube-lvl47"},
            },
            worker_resources={"archlinux": no_docker_arch, "builder-2": builder2_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(nodocker_spill.spawn_actions), 1)
        self.assertEqual(nodocker_spill.spawn_actions[0].machine, "builder-2")

        weak_cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="always",
            master_max_auto_lanes=2,
            worker_auto_lanes={"archlinux": 1, "weak-worker": 2},
            preflight_admission=False,
        )
        weak_fallback = evaluate_proactive_tick(
            weak_cfg,
            candidates=[cand],
            lanes=[busy_arch],
            fleet_role="master",
            online_workers=["archlinux", "weak-worker"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-spill1"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={
                "archlinux": {"kube-lvl47": "/home/arch/code/kube-lvl47"},
                "weak-worker": {"kube-lvl47": "/home/weak/code/kube-lvl47"},
            },
            worker_resources={"archlinux": self.arch_res, "weak-worker": self.weak_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(weak_fallback.spawn_actions), 1)
        self.assertEqual(weak_fallback.spawn_actions[0].machine, "")

        no_master_cfg = ProactiveConfig(
            enabled=True,
            mode="propose_and_labeled",
            master_spawn_policy="never",
            worker_auto_lanes={"archlinux": 1, "weak-worker": 2},
            preflight_admission=False,
        )
        weak_spill = evaluate_proactive_tick(
            no_master_cfg,
            candidates=[cand],
            lanes=[busy_arch],
            fleet_role="master",
            online_workers=["archlinux", "weak-worker"],
            host_capabilities=_make_caps("bay-claw"),
            local_issue_paths={("kube-lvl47", "kube-spill1"): "/home/linroot/code/kube-lvl47"},
            worker_repo_paths={
                "archlinux": {"kube-lvl47": "/home/arch/code/kube-lvl47"},
                "weak-worker": {"kube-lvl47": "/home/weak/code/kube-lvl47"},
            },
            worker_resources={"archlinux": self.arch_res, "weak-worker": self.weak_res},
            local_resources=self.bay_res,
            now=1000.0,
        )
        self.assertEqual(len(weak_spill.spawn_actions), 1)
        self.assertEqual(weak_spill.spawn_actions[0].machine, "weak-worker")

    def test_rank_workers_preserves_multi_prefer_hosts_order(self) -> None:
        req = detect_heavy_build_requirements(
            "Rebuild image",
            repo="kube-lvl47",
            build_node_rules=[
                {
                    "name": "ordered-hosts",
                    "repos": ["kube-lvl47"],
                    "prefer_hosts": ["host-a", "host-b"],
                }
            ],
        )
        assert req is not None
        ranked = rank_workers_for_heavy_build(
            ["host-b", "host-c", "host-a"],
            heavy_req=req,
            worker_resources={
                "host-a": HostResources(cpu_count=8, free_ram_gb=16.0, free_disk_gb=20.0, docker_daemon_ok=True),
                "host-b": HostResources(cpu_count=32, free_ram_gb=64.0, free_disk_gb=80.0, docker_daemon_ok=True),
                "host-c": HostResources(cpu_count=64, free_ram_gb=128.0, free_disk_gb=100.0, docker_daemon_ok=True),
            },
        )
        self.assertEqual(ranked, ("host-a", "host-b", "host-c"))


class TestRoutingHintsAndSpawnRouting(unittest.TestCase):
    def test_build_routing_hints_archlinux_vs_bay_claw_fallback(self) -> None:
        req = detect_heavy_build_requirements("Rebuild docker/ffmpeg-qsv", repo="kube-lvl47")
        assert req is not None
        arch_hints = build_routing_hints(
            req,
            target_host="archlinux",
            host_resources=HostResources(
                cpu_count=16,
                free_ram_gb=54.3,
                free_disk_gb=26.0,
                docker_daemon_ok=True,
                docker_registry_auth=True,
                gpu_vendors=("nvidia",),
                intel_qsv_capable=False,
                nvidia_gpu=True,
            ),
            routed_by="spawn_auto",
        )
        self.assertEqual(arch_hints["recommended_build_jobs"], 8)
        self.assertIn("wolfi-proxy.py", arch_hints["wolfi_proxy"])
        self.assertEqual(arch_hints["hardware_smoke_host"], "bay-claw")
        self.assertIn("docker save | ssh bay-claw docker load", arch_hints["hardware_smoke_handoff"])

        bay_hints = build_routing_hints(
            req,
            target_host="bay-claw",
            host_resources=HostResources(
                cpu_count=4,
                free_ram_gb=9.2,
                free_disk_gb=20.9,
                docker_daemon_ok=True,
                docker_registry_auth=True,
                gpu_vendors=("intel",),
                intel_qsv_capable=True,
                nvidia_gpu=False,
            ),
            fallback_used=True,
            fallback_reason="no_eligible_high_cpu_worker_available",
            routed_by="spawn_auto",
        )
        self.assertIsNone(bay_hints["recommended_build_jobs"])
        self.assertTrue(bay_hints["fallback_used"])
        self.assertIn("locally", bay_hints["hardware_smoke_handoff"])

    def test_controller_spawn_writes_routing_hints_only_for_heavy_builds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "kube-lvl47"
            repo.mkdir()
            (repo / ".git").mkdir()
            wt_base = root / "worktrees"
            ledger = FactoryLedger(root / "factory.sqlite")
            fleet_cfg = FleetConfig(role="worker", host_name="archlinux")
            ctl = FactoryController(
                ledger=ledger,
                fleet_config=fleet_cfg,
                proactive_config=ProactiveConfig(enabled=True),
                dry_run=False,
            )
            fake_base = types.SimpleNamespace(
                base_ref="origin/master",
                base_sha="abc123",
                fallback_used=False,
                fetch_attempted=False,
                fetch_ok=True,
                source="origin_fresh",
                fetch_error="",
                primary_behind_count=0,
                primary_dirty=False,
                warning="",
                to_dict=lambda: {"base_ref": "origin/master", "base_sha": "abc123", "fallback_used": False},
            )
            fake_gate_decision = {"lanes": 2, "brain_model": "gemini-4-neon-high", "builder_model": "gemini-helium-high"}
            fake_gate = types.SimpleNamespace(
                decision=fake_gate_decision,
                to_dict=lambda: {"decision": fake_gate_decision},
            )
            fake_policy = types.SimpleNamespace(
                repo_name="kube-lvl47",
                repo_root=str(repo),
                default_branch="master",
                delivery_style="pr_ci",
                delivery_profile=None,
                has_ci=True,
                validation_commands=[],
                worktree_include_files=[],
                to_dict=lambda: {"repo_name": "kube-lvl47"},
            )
            arch_res = HostResources(
                cpu_count=16,
                free_ram_gb=54.0,
                free_disk_gb=26.0,
                docker_daemon_ok=True,
                docker_registry_auth=True,
                gpu_vendors=("nvidia",),
                intel_qsv_capable=False,
                nvidia_gpu=True,
            )
            def _fake_subproc_run(cmd, *a, **kw):
                if isinstance(cmd, list) and len(cmd) >= 2 and cmd[:2] == ["git", "show-ref"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                if isinstance(cmd, list) and len(cmd) >= 4 and cmd[:3] == ["git", "worktree", "add"]:
                    Path(cmd[3]).mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_origin_base", return_value=fake_base),
                mock.patch("lib.controller.probe_host_resources", return_value=arch_res),
                mock.patch("lib.controller.subprocess.run", side_effect=_fake_subproc_run),
                mock.patch.object(ctl.jev, "gate1_intake", return_value=fake_gate),
                mock.patch.object(ctl, "_start_lane_panes", return_value=(None, None, None, [])),
            ):
                heavy_lane = ctl.spawn(
                    repo,
                    "kube-h1",
                    title="Rebuild docker/ffmpeg-qsv",
                    body="Update media-driver",
                    worktree_base_dir=wt_base,
                    use_herdr_worktree=False,
                    focus=False,
                )
                heavy_task = json.loads((Path(heavy_lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
                self.assertIn("routing_hints", heavy_task)
                self.assertEqual(heavy_task["routing_hints"]["recommended_build_jobs"], 8)
                self.assertEqual(heavy_task["routing_hints"]["hardware_smoke_host"], "bay-claw")
                self.assertIn("routing_hints", heavy_lane.pipeline_meta)

                light_lane = ctl.spawn(
                    repo,
                    "kube-l1",
                    title="Update docs typo",
                    body="Minor text fix",
                    worktree_base_dir=wt_base,
                    use_herdr_worktree=False,
                    focus=False,
                )
                light_task = json.loads((Path(light_lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
                self.assertNotIn("routing_hints", light_task)
                self.assertNotIn("routing_hints", light_lane.pipeline_meta)

                ctl_disabled = FactoryController(
                    ledger=FactoryLedger(root / "factory-disabled.sqlite"),
                    fleet_config=fleet_cfg,
                    proactive_config=ProactiveConfig(enabled=True, heavy_build_routing=False),
                    dry_run=False,
                )
                with (
                    mock.patch.object(ctl_disabled.jev, "gate1_intake", return_value=fake_gate),
                    mock.patch.object(ctl_disabled, "_start_lane_panes", return_value=(None, None, None, [])),
                ):
                    disabled_lane = ctl_disabled.spawn(
                        repo,
                        "kube-off1",
                        title="Rebuild docker/ffmpeg-qsv",
                        body="Update media-driver",
                        worktree_base_dir=wt_base,
                        use_herdr_worktree=False,
                        focus=False,
                    )
                disabled_task = json.loads((Path(disabled_lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
                self.assertNotIn("routing_hints", disabled_task)
                self.assertNotIn("routing_hints", disabled_lane.pipeline_meta)

                with (
                    mock.patch("lib.controller.has_onboarded_beads", return_value=True),
                    mock.patch("lib.controller._read_beads_issue", return_value={"labels": ["heavy-build"]}),
                ):
                    labeled_lane = ctl.spawn(
                        repo,
                        "kube-lbl-title",
                        title="Routine task title",
                        body="Uses bead label",
                        worktree_base_dir=wt_base,
                        use_herdr_worktree=False,
                        focus=False,
                    )
                labeled_task = json.loads((Path(labeled_lane.worktree_path) / ".factory" / "task.json").read_text(encoding="utf-8"))
                self.assertIn("routing_hints", labeled_task)
                self.assertEqual(labeled_task["routing_hints"]["profile"], "heavy-native-build")

    def test_cmd_spawn_auto_routing_no_loop_and_new_bead_sync(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        parser = ctl_mod.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "kube-lvl47"
            repo.mkdir()
            ledger = FactoryLedger(root / "factory.sqlite")
            fleet_cfg = FleetConfig(role="master", host_name="bay-claw")
            ctl = FactoryController(
                ledger=ledger,
                fleet_config=fleet_cfg,
                proactive_config=ProactiveConfig(enabled=True, master_spawn_policy="always"),
                dry_run=False,
            )
            fake_policy = mock.MagicMock(
                repo_name="kube-lvl47",
                repo_root=str(repo),
                default_branch="master",
                delivery_style="pr_ci",
            )
            arch_snap = RemoteHostSnapshot(
                machine="archlinux",
                state="connected",
                ok=True,
                role="worker",
                max_lanes=4,
                host_resources={
                    "cpu_count": 16,
                    "free_ram_gb": 54.0,
                    "free_disk_gb": 26.0,
                    "docker_daemon_ok": True,
                    "docker_registry_auth": True,
                    "gpu_vendors": ["nvidia"],
                    "intel_qsv_capable": False,
                    "nvidia_gpu": True,
                },
                beads_snapshot={"repo_paths": ["/home/arch/code/kube-lvl47"]},
            )
            bay_res = HostResources(
                cpu_count=4,
                free_ram_gb=9.2,
                free_disk_gb=20.9,
                docker_daemon_ok=True,
                docker_registry_auth=True,
                gpu_vendors=("intel",),
                intel_qsv_capable=True,
                nvidia_gpu=False,
            )
            created_bead = mock.MagicMock(id="kube-new1", title="Rebuild ffmpeg-qsv", description="media-driver")

            args = parser.parse_args(["spawn", "--repo", str(repo), "--new", "Rebuild ffmpeg-qsv", "--no-focus"])
            buf = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch.object(ctl_mod, "create_bead", return_value=created_bead),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[arch_snap]) as mock_collect,
                mock.patch("lib.controller.probe_host_resources", return_value=bay_res),
                mock.patch.object(ctl_mod, "sync_fleet_beads", return_value={"ok": True}) as mock_sync,
                mock.patch.object(ctl_mod, "run_remote_factory_json", return_value={"lane_id": "kube-lvl47-new1"}) as mock_remote,
                mock.patch.dict(os.environ, {"FACTORY_REMOTE_EXEC": ""}, clear=False),
                contextlib.redirect_stdout(buf),
            ):
                rc = ctl_mod.cmd_spawn(args)
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["routed_to"], "archlinux")
            mock_sync.assert_called_once()
            self.assertIn("--build-host", mock_remote.call_args.args[1])
            self.assertIn("local", mock_remote.call_args.args[1])
            mock_collect.assert_called_once()

            args_lbl = parser.parse_args(
                [
                    "spawn",
                    "--repo",
                    str(repo),
                    "kube-lbl1",
                    "--title",
                    "Routine task title",
                    "--label",
                    "heavy-build",
                    "--no-focus",
                ]
            )
            buf_lbl = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch.object(ctl_mod, "_read_beads_issue", return_value={"title": "Routine task title", "labels": ["build-host:archlinux"]}),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[arch_snap]),
                mock.patch("lib.controller.probe_host_resources", return_value=bay_res),
                mock.patch.object(ctl_mod, "run_remote_factory_json", return_value={"lane_id": "kube-lvl47-lbl1"}) as mock_remote_lbl,
                mock.patch.dict(os.environ, {"FACTORY_REMOTE_EXEC": ""}, clear=False),
                contextlib.redirect_stdout(buf_lbl),
            ):
                rc_lbl = ctl_mod.cmd_spawn(args_lbl)
            self.assertEqual(rc_lbl, 0)
            forwarded_lbl = mock_remote_lbl.call_args.args[1]
            self.assertIn("--label", forwarded_lbl)
            self.assertIn("heavy-build", forwarded_lbl)
            self.assertIn("build-host:archlinux", forwarded_lbl)

            local_lane = _make_lane("kube-local1", "kube-new1")
            buf_fb = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch.object(ctl_mod, "_read_beads_issue", return_value={"title": "Rebuild ffmpeg-qsv", "labels": []}),
                mock.patch("lib.controller.collect_fleet_snapshots", return_value=[arch_snap]),
                mock.patch("lib.controller.probe_host_resources", return_value=bay_res),
                mock.patch.object(ctl_mod, "run_remote_factory_json", side_effect=RuntimeError("ssh timeout")),
                mock.patch.object(ctl, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
                mock.patch.object(ctl, "spawn", return_value=local_lane) as mock_fb_spawn,
                mock.patch.dict(os.environ, {"FACTORY_REMOTE_EXEC": ""}, clear=False),
                contextlib.redirect_stdout(buf_fb),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                rc_fb = ctl_mod.cmd_spawn(
                    parser.parse_args(["spawn", "--repo", str(repo), "kube-fb1", "--title", "Rebuild ffmpeg-qsv", "--no-focus"])
                )
            self.assertEqual(rc_fb, 0)
            mock_fb_spawn.assert_called_once()
            self.assertTrue(mock_fb_spawn.call_args.kwargs["routing_meta"]["fallback_used"])
            args_loop = parser.parse_args(["spawn", "--repo", str(repo), "kube-new1", "--title", "Rebuild ffmpeg-qsv", "--no-focus"])
            buf_loop = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch.object(ctl, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
                mock.patch("lib.controller.collect_fleet_snapshots") as mock_collect_loop,
                mock.patch.object(ctl, "spawn", return_value=local_lane) as mock_local_spawn,
                mock.patch.dict(os.environ, {"FACTORY_REMOTE_EXEC": "1"}, clear=False),
                contextlib.redirect_stdout(buf_loop),
            ):
                rc_loop = ctl_mod.cmd_spawn(args_loop)
            self.assertEqual(rc_loop, 0)
            mock_collect_loop.assert_not_called()
            mock_local_spawn.assert_called_once()

            args_local = parser.parse_args(["spawn", "--repo", str(repo), "kube-new1", "--title", "Rebuild ffmpeg-qsv", "--build-host", "local", "--no-focus"])
            buf_local = io.StringIO()
            with (
                mock.patch.object(ctl_mod, "_make_controller", return_value=ctl),
                mock.patch.object(ctl_mod, "resolve_repo_policy", return_value=fake_policy),
                mock.patch("lib.controller.resolve_repo_policy", return_value=fake_policy),
                mock.patch.object(ctl, "check_honcho_readiness", return_value={"ok": True, "detail": "ok"}),
                mock.patch("lib.controller.collect_fleet_snapshots") as mock_collect_local,
                mock.patch.object(ctl, "spawn", return_value=local_lane),
                contextlib.redirect_stdout(buf_local),
            ):
                rc_local = ctl_mod.cmd_spawn(args_local)
            self.assertEqual(rc_local, 0)
            mock_collect_local.assert_not_called()

    def test_role_prompts_mention_routing_hints_within_line_cap(self) -> None:
        prompts_dir = DOTFILES_ROOT / "factory" / ".config" / "factory" / "prompts"
        for name in ("brain.md", "builder.md", "orchestrator.md"):
            text = (prompts_dir / name).read_text(encoding="utf-8")
            self.assertIn("routing_hints", text, f"{name} missing routing_hints")
            self.assertLess(len(text.splitlines()), 80, f"{name} exceeds 80-line cap")


if __name__ == "__main__":
    unittest.main()
