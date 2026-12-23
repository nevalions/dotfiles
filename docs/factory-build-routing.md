# Factory Heavy-Build Worker Routing

Factory automatically routes heavy native Docker and Wolfi build beads (such as `kube-lvl47` `ffmpeg-qsv`, `media-driver`, `vpl-gpu-rt`, and explicit `heavy-build` / `build-host:<host>` / `build_node_rules` workloads) to higher-CPU/RAM online workers across both `factory-ctl proactive tick` and `factory-ctl spawn`.

No manual edit to `~/.config/factory/proactive.json` is required after `factory-ctl fleet sync-dotfiles`: `heavy_build_routing` defaults to `true` and built-in `ffmpeg-qsv` and `heavy-native-build` profiles are active out of the box.

## Host Resource & GPU Capability Probing

- `lib/capabilities.py` exposes `probe_drm_gpus()` (pure sysfs `/sys/class/drm/renderD*` read, mapping `0x8086` to `intel` with `intel_qsv_capable=True`, `0x10de` to `nvidia`, `0x1002` to `amd`), `HostResources`, `probe_host_resources()`, and `host_resources_from_capabilities()`.
- `HostCapabilities` records `gpu_vendors`, `intel_qsv_capable`, and `nvidia_gpu`; `factory-ctl fleet capabilities` prints a compact `gpu=...` token on the `Resources:` line.
- `lib/fleet.py` propagates `host_resources` inside `build_local_snapshot()` and `RemoteHostSnapshot` (including `summary_dict()`). It is intentionally excluded from `_HEAVY_SNAPSHOT_KEYS` so both full and core fleet caches retain it.

## Detection Precedence

`detect_heavy_build_requirements()` in `lib/proactive.py` evaluates candidates in order:

1. **Explicit bead label:** `build-host:<host>` (or `build_host:<host>`, case-insensitive prefix). Pins `prefer_hosts=(<host>,)`.
2. **Operator `build_node_rules`:** First matching declarative rule from `proactive.json`. Matches `repos` (if non-empty) AND at least one of `labels` or case-insensitive regex/substring `patterns` against `title + "\n" + description` (or repo-only when both `labels` and `patterns` are empty). Invalid regex patterns safely fall back to literal substring matching.
3. **Built-in `ffmpeg-qsv` profile:** Matches `ffmpeg-qsv`, `ffmpeg_qsv`, `docker/ffmpeg-qsv`, `media-driver`, `vpl-gpu-rt`, or `onevpl`. Requires `min_cpu=8`, `min_free_ram_gb=16.0`, `min_free_disk_gb=15.0`, `docker_daemon_ok`, `docker_registry_auth`, sets `prevent_master_steal=True`, `fallback_to_master=True`, `requires_intel_qsv_smoke=True`, and `hardware_smoke_host="bay-claw"`.
4. **Built-in `heavy-native-build` profile:** Matches explicit labels (`heavy-build`, `heavy-docker`, `wolfi-native`, `native-build`) OR combined Wolfi/native Docker compile cues (`Dockerfile.wolfi`, `apko`/`melange` builds, `wolfi` + native build/compile terms like `cmake`, `meson`, `gcc`, `clang`, `llvm`, `rust`, `cargo`, `native`, or `heavy native`/`native docker build`). Routine Helm chart bumps, Renovate YAML PRs, and pure Python/docs beads are unaffected.

## Declarative `build_node_rules` Schema (Optional)

Add optional overrides to `~/.config/factory/proactive.json` (preserved across `factory-ctl proactive init`). Set `FACTORY_PROACTIVE_HEAVY_BUILD_ROUTING=0` to disable routing temporarily.

```json
{
  "heavy_build_routing": true,
  "build_node_rules": [
    {
      "name": "ffmpeg-qsv-custom",
      "repos": ["kube-lvl47"],
      "patterns": ["ffmpeg[-_]qsv", "media-driver", "vpl-gpu-rt"],
      "labels": ["heavy-build"],
      "prefer_hosts": ["archlinux"],
      "min_cpu": 8,
      "min_free_ram_gb": 16.0,
      "min_free_disk_gb": 15.0,
      "require_docker": true,
      "require_harbor_auth": true,
      "prevent_master_steal": true,
      "fallback_to_master": true,
      "requires_intel_qsv_smoke": true,
      "hardware_smoke_host": "bay-claw",
      "hints": {}
    }
  ]
}
```

## Resource-Aware Scoring & Fallback

- Eligible online workers are ranked descending by `(prefer_host, docker_daemon_ok, docker_registry_auth, meets_thresholds, cpu_count, free_ram_gb, free_disk_gb, preferred_worker, -orig_idx)`.
- Workers reporting `docker_daemon_ok=False` when `require_docker=True` rank lowest and are skipped when a Docker-ready host exists.
- **Steal protection:** On Master HQ, even when `master_spawn_policy == "always"`, a heavy build originating locally routes to the highest-ranked online worker that has a free slot, the repo (including `worker_repo_paths` even when 0 open beads are currently synced for that repo), Docker readiness, and better resources than Master.
- **Clean fallback:** If all eligible workers are offline, full, missing the repo, or lack Docker:
  - When `fallback_to_master` is `true` (default), routing falls back to Master HQ subject to `master_spawn_policy`, `master_allow_repos`, `master_max_auto_lanes`, and host capability checks.
  - When `fallback_to_master` is `false`, `proactive` defers the bead in `skipped_incapable` (`heavy_build_worker_unavailable`) and `factory-ctl spawn` fails cleanly with guidance to pass `--build-host local`.
- Non-heavy beads preserve existing `preferred_worker` / `ordered_workers` routing and `.factory/task.json` output unchanged.

## `factory-ctl spawn --build-host`

```bash
factory-ctl spawn --repo ~/code/kube-lvl47 kube-xyz --build-host auto
factory-ctl spawn --repo ~/code/kube-lvl47 kube-xyz --build-host local
factory-ctl spawn --repo ~/code/kube-lvl47 kube-xyz --build-host archlinux
```

- `--build-host auto` (default) short-circuits locally when the bead is not heavy, `heavy_build_routing` is disabled, the host is not Master HQ, or `FACTORY_REMOTE_EXEC=1`.
- When forwarding a heavy bead created via `--new`, `factory-ctl` runs a best-effort targeted `sync_fleet_beads` for that repo and target machine before dispatching remotely.
- Remote invocations always pass `--build-host local` to prevent forwarding loops.
- Existing local lanes always resume locally before auto-routing runs.
- On `proactive` execution, `routing_decisions` is persisted in `ProactiveTickPlan` and attached to `proactive_spawn` ledger events while keeping the remote spawn CLI argv unchanged.

## `ffmpeg-qsv` Two-Host Workflow (`kube-6hzgm` / `58721457`)

For heavy builds, `Controller.spawn()` writes `routing_hints` into `.factory/task.json` and `pipeline_meta["routing_hints"]` (omitted for non-heavy beads).

- **High-CPU build host (`archlinux`, 16 vCPU, NVIDIA `0x10de:0x1e04`, no Intel QSV):**
  - `recommended_build_jobs`: `8` (computed as `min(12, max(8, cpu_count // 2))` for `cpu_count >= 12`).
  - `wolfi_proxy`: `BUILD_PROXY=http://127.0.0.1:3128` via SSH tunnel to `ex_swiss` running `~/code/build-host/wolfi-proxy.py` (direct `packages.wolfi.dev` returns 403).
  - Run image build, static smoke checks, and unfiltered Trivy scan on `archlinux`.
  - `hardware_smoke_handoff`: validate Intel QSV `hardware_smoke.py` on `bay-claw` `/dev/dri/renderD128` via `docker save | ssh bay-claw docker load` (or immutable pre-pin publish) before updating `streaming/` deploy pins.
- **Fallback Intel QSV host (`bay-claw`, 4 vCPU, Intel `0x8086:0xa788`):**
  - `recommended_build_jobs`: `null` (omit `BUILD_JOBS` to preserve `docker/ffmpeg-qsv/build.sh` default `2` and BuildKit cache keys).
  - Runs Intel QSV `hardware_smoke.py` locally against `/dev/dri/renderD128`.
