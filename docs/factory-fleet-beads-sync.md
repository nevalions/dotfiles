# Factory Fleet Beads Auto-Sync

The Workday Herdr Agent Factory automatically keeps embedded Dolt Beads databases
converged between Master HQ and worker hosts while preserving offline resilience
and standalone localhost autonomy.

## Configuration

Set `beads_sync_interval_s` in `~/.config/factory/proactive.json`:

```json
{
  "beads_sync_interval_s": 600.0
}
```

| Interface | Name | Default | Notes |
| --- | --- | --- | --- |
| Config key | `beads_sync_interval_s` | `600.0` | Seconds between periodic fleet syncs in `proactive tick`; `0` disables |
| Env override | `FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S` | unset | Overrides `proactive.json`; clamped to `>= 0.0` |
| CLI flag | `factory-ctl proactive init --beads-sync-interval <seconds>` | preserves existing | Writes `beads_sync_interval_s` into `proactive.json` |

## Periodic Sync in `proactive tick`

On Master HQ (`role == "master"`), `FactoryController.tick_proactive` runs a
throttled, non-blocking, fail-open `fleet.py:sync_fleet_beads` step after
discovering local Bead repos and before collecting local Beads or remote fleet
snapshots.

- **Disabled / dry-run / non-master:** skipped immediately (`disabled`,
  `dry_run`, or `not_master`). Standalone hosts never invoke `hc` or network
  Dolt sync during periodic ticks.
- **Concurrency guard:** acquires an in-process non-blocking `threading.Lock`
  and a cross-process non-blocking `fcntl.flock(LOCK_EX | LOCK_NB)` on
  `<ledger_dir>/proactive-beads-sync.lock`. Concurrent runs immediately skip
  with `reason: "busy"`.
- **Persisted throttle:** records `last_sync_at` atomically in
  `<ledger_dir>/proactive-beads-sync.json` (never inside `.beads/`). Runs
  within `beads_sync_interval_s` skip with `reason: "throttled"`, even when
  `tick_proactive(force=True)` bypasses `poll_interval_s`.
- **Offline isolation & fail-open:** unreachable peers (for example `asus-nix`)
  are reported in `offline_machines` without blocking or failing localhost or
  online workers (for example `archlinux`). Exceptions are caught, recorded as
  `proactive_beads_sync` ledger events (`trigger: "periodic"`), and throttled
  until the next interval.

`factory-ctl proactive status` includes recent `proactive_beads_sync` events.

## Targeted Missing-Issue Retry on Spawn

When a newly created or labeled Bead has not yet replicated before dispatch,
the Factory performs at most **one** targeted single-repo `fleet sync-beads`
retry:

1. **`execute_proactive_plan` (Master dispatch):** if a remote or local spawn
   raises an exception classified by `beads.is_missing_issue_error(err, issue_id)`
   (never matching missing `.beads` DB errors, locks, timeouts, or generic
   command/file errors), `sync_beads_fn(canon_repo, target_machine)` runs once,
   logs a `proactive_beads_sync` event (`trigger: "missing_issue_retry"`), and
   retries the spawn once.
2. **`FactoryController.spawn` (direct / worker / standalone spawn):** when
   `title` is omitted and `_read_beads_issue` returns `{}` on an onboarded
   `.beads/` repo, `_probe_beads_issue` checks whether the issue is genuinely
   missing:
   - **Master:** runs `sync_fleet_beads(..., repo_filter=[canon_repo])`.
   - **Worker:** asks Master via `factory-ctl fleet sync-beads --repo <name> --machine <self> --json`
     and falls back to local-only `sync_fleet_beads` if Master is unreachable or
     reports not-ok. If the issue is still missing after retry, `spawn` raises
     `RuntimeError("Issue <id> not found ...")` instead of creating an empty
     lane.
   - **Standalone:** runs `local_only=True` `sync_fleet_beads` (zero `hc` calls,
     skips remote-less repos cleanly) and preserves local fallback if still
     missing.

## Preserved Dolt Safety Invariants

All Dolt sync operations reuse `fleet.py:sync_fleet_beads` ->
`beads.py:sync_local_beads_repos` -> `sync_local_repo_dolt`:

- Mutating `bd` writes and Dolt syncs hold `_repo_bd_lock` outside `.beads/`.
- `bd dolt pull` runs before `bd dolt push --no-adopt` (never `--force` or
  `--yes`); pull failure stops push immediately.
- Remote-less repos skip cleanly (`skipped_no_remote`) and repos lacking remote
  `refs/dolt/data` skip cleanly (`skipped_no_remote_dolt_ref`).
- Multi-host 2-pass `converge_pull` remains intact inside `sync_fleet_beads`.
- Periodic lock and throttle files live alongside the ledger DB, never inside
  repository `.beads/` directories.

## SSH Rate Limiting, Multiplexing & Staggering

To stay well below HAProxy's per-source `sc0_conn_rate > 60/60s` cap on
`git.butakov.su:2222` without editing `~/.ssh/config` or weakening HAProxy
guardrails:

- **Scoped OpenSSH ControlMaster (`lib/ssh_mux.py`):** During background
  `probe_local_repo_freshness(fetch=True)` and `sync_local_beads_repos` sweeps,
  Factory injects a temporary `GIT_SSH_COMMAND` with `BatchMode=yes`,
  `ControlMaster=auto`, `ControlPath=<0700-tmp-dir>/%C`, `ControlPersist=30s`,
  `ConnectionAttempts=1`, and bounded `ConnectTimeout`. OpenSSH CLI `-o` flags
  override `~/.ssh/config`'s `ControlMaster no` and `ConnectionAttempts 3`
  only for that sweep. Existing caller-supplied `GIT_SSH_COMMAND` values are
  preserved untouched, and sockets are explicitly exited (`ssh -O exit`) and
  removed when the sweep finishes.
- **No-op `bd dolt push` skip:** After a successful push (or clean pull matching
  saved state), `beads.py` records the remote signature, branch, and Dolt commit
  hash from `bd --readonly vc status --json` outside `.beads/`. Subsequent ticks
  skip `bd dolt push --no-adopt` only when the remote signature, branch, and
  commit match with no uncommitted changes, no active merge, and no merge
  activity from `bd dolt pull`. Any missing state, probe error, commit delta,
  uncommitted change, merge, or remote change fails safe and pushes.
- **Targeted convergence pull:** In `sync_fleet_beads`, the 2nd-pass
  `converge_pull` inspects `pushed_repos` reported by later hosts. If no later
  host pushed any repo (and `bootstrap` is false), the convergence pull is
  skipped (`reason: "no_remote_pushes"`); otherwise it passes only the union of
  pushed repos as `repo_filter`. Legacy remote payloads lacking explicit push
  tracking fail safe to a full convergence pull.
- **Inter-repo pacing & remote timeout budget:** Network-backed repos are paced
  between sweeps (`0.5s` default for `git_freshness`, `0.4s` for `beads` sync;
  `1.5s` automatically when `FACTORY_SSH_MUX=0`). Local filesystem remotes,
  `no_remote`, `pinned`, and `dry_run` paths never sleep. Full-fleet periodic
  remote `sync-beads` RPCs use a `180s` minimum timeout budget (`45s` for
  targeted `--repo` syncs) while preserving per-repo timeouts.
- **`git_freshness` staggering & collision avoidance:** Master/standalone hosts
  default to `900s` (`master` starts offset by `180s` from startup) and worker
  hosts default to `1800s` with a deterministic hostname hash offset in
  `[300s, 900s)`. On Master HQ, `_maybe_kick_git_freshness_async` defers while
  `proactive` `sync_fleet_beads` is locked or ran within `120s`, and
  `_maybe_sync_fleet_beads_for_proactive` defers with
  `reason: "git_freshness_active"` while the background `git_freshness` thread
  is running.

| Env var | Default | Notes |
| --- | --- | --- |
| `FACTORY_SSH_MUX` | `1` | `0`/`false`/`no`/`off` disables scoped ControlMaster |
| `FACTORY_GIT_FRESHNESS_MAX_WORKERS` | `1` | Clamped `1..4` |
| `FACTORY_GIT_FRESHNESS_PACE_S` | `0.5` (`1.5` unmuxed) | Seconds between network fetches |
| `FACTORY_GIT_FRESHNESS_INTERVAL_S` | `900` (`1800` worker) | `<= 0` disables background watcher |
| `FACTORY_GIT_FRESHNESS_WORKER_INTERVAL_S` | `1800` | Worker default when `INTERVAL_S` unset |
| `FACTORY_GIT_FRESHNESS_OFFSET_S` | role-based | Explicit startup stagger override (`>= 0`) |
| `FACTORY_GIT_FRESHNESS_BEADS_OFFSET_S` | `120` | Min gap after `proactive` beads sync (`0` disables) |
| `FACTORY_BEADS_SYNC_PACE_S` | `0.4` (`1.5` unmuxed) | Seconds between networked Beads repo syncs |
| `FACTORY_BEADS_SYNC_STATE_DIR` | XDG state / lock dir sibling | Overrides Dolt sync-state directory (outside `.beads/`) |
