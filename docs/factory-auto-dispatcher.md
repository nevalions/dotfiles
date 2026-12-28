# Factory Auto-Dispatcher & Multi-Stage Pipeline Advancer

`factory/.config/factory/lib/dispatcher.py` implements `AutoDispatcher`, a durable, SQLite-backed autonomous dispatcher and stage advancer embedded inside `factory-watch.service` / `FactoryController.process_all()`.

## Purpose

- Continuously discovers ready `auto-factory`, `pipeline`, and `niche-pipeline` beads across onboarded local repos and connected fleet worker snapshots.
- Persists durable pipeline and item state (`dispatch_pipelines`, `dispatch_items`) in `state.db` under WAL mode so watcher restarts and crashes recover automatically without double-spawning.
- Resolves `origin/<default>` via `git_freshness.resolve_origin_base` before spawning local lanes; when `require_origin_fresh=true` and an `origin` remote exists, failed fetches retry with exponential backoff instead of spawning on stale local refs.
- Advances active local lanes when stage artifacts are complete (`auto_advance_lanes=true`) and automatically unblocks/chains downstream dependent stages on completion.
- Enforces strict autonomy guardrails: bounded `max_concurrent_lanes`, per-bead retries with exponential backoff, per-bead circuit breaker, dead-lettering with persistent deduplicated alerts (`source="dispatcher_dead_letter"`), and explicit pause-for-user strictly on `HUMAN_DECISION` gates (`paused_human_decision`) or manual deploy holds (`paused_manual_deploy`).
- Emits structured `dispatcher_*` events into `state.db` and syncs progress back to Thinker via `POST /api/factory/bead-actions/{id}/progress`.

## Configuration (`~/.config/factory/dispatcher.json`)

Default posture is `enabled: false` (matching `proactive.json`, `thinker-watch.json`, `kube-watch.json`, `agy-watch.json`, and `jev-watch.json`). Override via `FACTORY_DISPATCHER_CONFIG`, `FACTORY_DISPATCHER_ENABLED`, or `FACTORY_DISPATCHER_PAUSED`.

Key fields:
- `enabled` (`false`), `paused` (`false`), `poll_interval_s` (`30.0`)
- `max_concurrent_lanes` (`3`), `lease_seconds` (`180.0`)
- `max_attempts` (`3`), `base_backoff_s` (`60.0`), `max_backoff_s` (`1800.0`)
- `circuit_breaker_threshold` (`2`), `circuit_breaker_cooldown_s` (`300.0`)
- `require_origin_fresh` (`true`), `auto_advance_lanes` (`true`)
- `dispatch_labels` (`["auto-factory", "pipeline", "niche-pipeline"]`)
- `human_gate_labels` (`["human-decision", "human-gate", "needs-human", "await-human"]`)
- `allow_repos` (`[]`), `disabled_repos` (`[]`), `inherit_proactive_disabled_repos` (`true`)
- `sync_thinker_progress` (`true`)

## Pipeline Metadata

Multi-stage workflows can be expressed either via `factory-ctl dispatcher enqueue` / `AutoDispatcher.register_pipeline(...)` or directly on Beads using:
- Labels: `pipeline:<id>`, `stage:<n|name>`, `deploy-mode:manual|auto`, `human-decision`, `human-gate`
- Key-value lines in description/notes: `pipeline_id:`, `stage:`, `stage_order:`, `depends_on:`, `human_decision_gate:`, `deploy_mode:`
- Standard Beads blocking dependencies (epic `parent-child` relationships remain non-blocking via `proactive.extract_open_blocking_dependencies`).

## CLI Commands

```bash
factory-ctl dispatcher init [--enable]
factory-ctl dispatcher status [--json]
factory-ctl dispatcher tick [--force] [--dry-run] [--json]
factory-ctl dispatcher pause
factory-ctl dispatcher resume [<item_key>]
factory-ctl dispatcher list [--status <st>] [--pipeline <id>] [--json]
factory-ctl dispatcher enqueue --repo <name> --issue <id> [--repo-path <path>] [--pipeline <id>] [--stage <name>] [--stage-order <n>] [--depends-on <id>] [--human-gate] [--deploy-mode auto|manual]
factory-ctl dispatcher requeue <item_key> [--keep-attempts]
factory-ctl config dispatcher [--enabled true|false] [--paused true|false] [--max-concurrent-lanes <n>] [--require-origin-fresh true|false] [--max-attempts <n>] [--poll-interval <s>]
```

## Crash Recovery & Guardrails

- **Atomic leases:** `acquire_dispatch_lease` uses a single conditional SQL `UPDATE` on `status = 'pending'`, preventing overlapping ticks/processes from double-spawning.
- **Expired lease recovery:** `recover_expired_leases` attaches expired `leased` items to any already-created lane (`running`) without incrementing attempts; otherwise it increments attempts/failures and applies backoff or dead-letters.
- **Strict pause-for-user rules:**
  - `paused_human_decision`: triggered on unmet `human_decision_gate`, lane `AWAIT_INTAKE` / `NEEDS_USER`, `.factory/intake_questions.json`, or `.factory/blocker.json` with `needs_human: true`. Never retries or dead-letters; resumes automatically when `record_operator_decision` or `factory-ctl dispatcher resume <item_key>` clears the gate.
  - `paused_manual_deploy`: triggered when a tracked release has `deploy_mode == "manual"` and `status` in `("await_deploy_approval", "stage_on_hold")`. Never dead-letters; resumes and completes once the release reaches `deployed` or `skipped`.
- **Proactive coexistence:** `FactoryController.tick_proactive()` passes active, paused, and dead-lettered dispatch item keys as `active_dispatch_keys` into `evaluate_proactive_tick(...)` so `proactive.py` never double-spawns a bead owned by `AutoDispatcher`.
