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
