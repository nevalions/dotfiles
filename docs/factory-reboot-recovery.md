# Factory Master HQ Reboot Recovery & Safe Lane Resume Design

This document audits how the Workday Herdr Agent Factory behaves during a hard reboot of Master HQ (`bay-claw`), distinguishes what already auto-recovers from what stays stuck or loses state, and specifies a minimal, idempotent recovery and lane-resume architecture with an immediate operator runbook and follow-up Bead breakdown.

**Status:** Research & design proposal (`dotfiles-3p2`, `local-only`; no runtime changes in this commit).
**Baseline:** `main` (`68a3f5c1c7f8ad11fcb55db593948b672fe96fd9`).

> **Scope note:** Every path, systemd unit, SQLite table, `.factory/` artifact, and Python symbol below was verified against tracked files in this repository. New components introduced by the design are explicitly marked **Proposed**. Live `bay-claw` runtime state (`loginctl` linger status, `herdr-core`/`herdr-app` startup ordering, and live `~/.local/state/factory/state.db` contents) was not probed during this research task and should be verified during P1 implementation.

## 1. Incident Summary (`2026-12-23` `bay-claw` Hard Reboot)

During the `2026-12-23` (`~07:40–07:46Z`) hard reboot of `bay-claw`, four distinct behaviors were observed. Each maps directly to current code paths:

1. **HQ singletons restarted, in-flight proactive subagent was lost.**
   `ceo` (`t37`) and `proactive` (`t59`) came back cleanly via Herdr session restore (`resume_agents_on_restore = true` + OSC 7577) and `FactoryController.restore_agents()`. However, `proactive`'s in-flight `kube-4w2i9` research subagent died with the server restart with no durable in-flight batch record to trigger re-triage or digest recovery.
2. **Local `RUN` lanes survived in `state.db` and worktrees, but all panes woke `idle` with zero auto-resume.**
   - `dotfiles-17i` (`implement`, panes `t1sd`/`t1sf`/`t1sg` all `idle`): builder `t1sg` had been waiting on background Python unittest `task-91` when the reboot killed it.
   - `kube-lvl47-kube-4w2i9` (`plan`, panes `t1sh`/`t1sj` both `idle`): brain `t1sh` stopped mid-intake/plan when its subagent was killed.
   Because `_lane_idle_since` (`controller.py:1581`) and `_lane_intake_seen_working` (`controller.py:1583`) are in-memory only, the watch loop had no boot marker to recognize a killed turn immediately. Detection waits for `FACTORY_STALE_IDLE_SECONDS` (default `300.0`s in `stats.py:1186`) plus up to two Jev Gate 2 (`gate2_watchdog`, `jev_questions.py:1251`) extensions (~10–15+ minutes), and then escalates to `NEEDS_CEO` / `NEEDS_USER` rather than resuming the lane.
3. **Immediate post-reboot network/git timeout storm (historical at `68a3f5c`, later mitigated by `5a6f388`).**
   `factory-watch.service` starts at `After=default.target` with no network, Tailscale, or SSH readiness gate. At baseline `68a3f5c`, tick 1 of `process_all()` kicked `sync_git_freshness_alerts(fetch=True)` immediately alongside `releases.tick_all()`, `_poll_fleet_master()`, `kube_watch`, and `proactive` (`5a6f388` subsequently added startup staggering — `180s` Master / `300–899s` Worker CRC offset — plus `120s` Beads sync gap and scoped SSH ControlMaster multiplexing). With `fetch_timeout=20.0` and `auto_pull_repo` default `timeout=20.0`, transient post-reboot routing delays produced `alert-100b23a17c8c` (`kube-4w2i9` `origin/master` fetch 20s timeout), `alert-f1651f1b0409` (`kube-lvl47` auto-pull 20s timeout), and a held `government-tenders` check on worker `archlinux` against Forgejo SSH (`139.100.237.84`).
4. **Remote worker lanes continued unaffected.**
   Worker lanes on `archlinux` (`ansible-6tdg`, `ansible-93o7`) completed normally and remained in `done` / Ready. Worker pending CEO wake packets survive in worker `state.db` (`ceo_wake_pending`) and are re-relayed or rehydrated once Master HQ returns (`_rehydrate_pending_ceo_wakes()` and `_poll_fleet_master()`).

## 2. Audit of Existing Boot, Restore, Watchdog & Persistence Mechanisms

### Systemd User Units (`factory/.config/systemd/user/`)

- `factory-watch.service`: `Type=simple`, `After=default.target`, `Restart=always`, `RestartSec=5`, `Environment=FACTORY_HERDR_BACKEND=app`, `Environment=FACTORY_HERDR_ATTACH=1`, `ExecStart=%h/.local/bin/factory-ctl watch --quiet --interval 10`, `WantedBy=default.target`. No network readiness dependency or boot grace window.
- `factory-worker-space.service`: `Type=oneshot`, `RemainAfterExit=yes`, `After=default.target factory-watch.service`, `Wants=factory-watch.service`, `ConditionPathExists=%h/.config/factory/fleet.json`, `ExecStart=%h/.local/bin/factory-ctl up --worker --if-worker --ensure-pane --no-focus`. Worker-only; **no Master HQ counterpart exists**.
- Timers: `factory-hq-rotate.timer` (`00,06,12,18:00:00`), `factory-schedules.timer` (`*:0/15`, `--if-master`), `factory-portfolio-sync.timer` (`23:30:00`, `--if-master`), `factory-agy-watch.timer` (`OnBootSec=5min`, `OnUnitActiveSec=1h`), and `factory-alert-reader-renew.timer` (`00,12:00:00`; its service already specifies `After=network-online.target`).
- `fleet.py:_ensure_factory_systemd_units` (`fleet.py:3112`) reads `~/.config/factory/fleet.json` role and enables `factory-watch.service` plus `factory-schedules.timer` and `factory-portfolio-sync.timer` on `master`, or `factory-worker-space.service` on `worker`, running `systemctl --user daemon-reload`.

### Herdr & AGY Session Persistence

- `herdr/.config/herdr/config.toml:261-263` sets `[session] resume_agents_on_restore = true` to restore agent panes into native conversation sessions after a server restart.
- `herdr/.config/herdr/agent-detection/agy.toml` (local override, `id = "agy"`, `version = "2026.11.30.1"`) detects blocked prompts (`permission_prompt`, `question_prompt`, `trust_prompt`, `legacy_permission_prompt`) and working indicators including AGY 1.5+ `subagent_working` (`\bsub:[1-9]\d*\b`, `^\s*●\s+Agent\(`) and `background_task_working` (`\btasks:[1-9]\d*\b`, `^\s*●\s+\[\d{2}:\d{2}:\d{2}\].*\brunning\b`, `·\s*[1-9]\d*\s+tasks?\b`).
- `factory/.config/factory/lib/osc7577.py`: `emit_self_resume()` (`:139`) emits HMAC-signed `\x1b]7577;...` reports when `OSC7577_TOKEN` and a TTY are present; `discover_agy_session_for_pid()` (`:217`) scans `/proc/<pid>/fd` symlinks; `build_agy_resume_args()` (`:390`) strips stale flags and appends `--resume <session_id>` only when the conversation exists on disk.
- `factory/.config/factory/lib/herdr_backends.py:1757`: `HerdrAppBackend.is_inside_herdr()` returns `True` when `HC_TERMINAL_ID` is set or `FACTORY_HERDR_ATTACH == "1"`.

### Controller Startup, Pane Revival & Watch Loop (`controller.py`)

- `up()` (`controller.py:4823`): when `existing_hq` exists (`:4850-4926`), it moves HQ to index `0`, focuses it, recovers CEO if missing, backfills missing `beads-watch`/`stats --watch` panes via `_ensure_beads_pane()` (`:2796`) / `_ensure_stats_pane()` (`:2830`), or calls `_revive_watch_in_workspace()` (`:2862`) if `not is_watch_running(...)`.
  - **Gap 1:** `up()` returns early on `existing_hq` and never calls `up_proactive()` (`:3053`), `up_decisions()` (`:3114`), or `up_deployments()` (`:3189`).
  - **Gap 2:** `_ensure_beads_pane()` and `_ensure_stats_pane()` return no-op when `len(panes) >= 4`, so bare-shell `beads-watch` or `stats --watch` panes in an existing 4-pane HQ are never revived in place.
  - **Gap 3:** `up_decisions()` and `up_deployments()` return `"already_running"` if the workspace exists without checking whether their TUI pane dropped back to a shell.
- `_up_worker()` (`:2931`) manages singleton `factory-worker` with `ensure_pane=True` calling `_revive_watch_in_workspace(..., require_shell=True)`.
- `restore_agents()` (`:12769`) and `_maybe_restore_dead_agent_panes()` (`:13013`) restore dead agent panes **only when `pane_is_shell(pane_id)` is true** (`herdr_client.py:598`), capped at 3 attempts per pane with cooldown. They launch `agy` back to an `idle` prompt using valid session IDs (`build_agy_resume_args()`), but never send a stage resume prompt.
- `_pane_agy_bootstrap_status()` (`:10242`) checks AGY readiness and model propagation (`model_mismatch=True` marks `ready=False`).
- `process_all()` (`:14911`) refreshes fleet config, collects agent statuses, runs `_maybe_restore_dead_agent_panes()`, singleton error recovery, CEO/proactive transitions, iterates active lanes (`HELD` -> `_maybe_auto_unhold_lane()` at `:15461`; others -> `process_lane()` at `:7446`, plus `_maybe_retry_stale_needs_ceo()`), runs `_process_done_cleanup()`, `self.releases.tick_all()`, `_maybe_auto_remediate_failed_releases()`, `_poll_fleet_master()` (`:14422`), `_ensure_deployments_visible_for_release()`, `_flush_pending_ceo_session_replay()`, `_enqueue_pending_human_decisions()`, `_rehydrate_pending_ceo_wakes()` (`:7010`), inbox flushes, and async slow watchers (`agy_watch`, `jev_watch`, `thinker_watch`, `wiki_hub`, `git_freshness`, `kube_watch`, `proactive`).
- Idle & stall watchdogs: `_track_lane_idle_seconds()` (`:9987`), `_maybe_handle_progress_stall()` (`:10021`), and `_maybe_handle_stale_idle()` (`:10117`) use `FACTORY_STALE_IDLE_SECONDS` (default `300.0`s, `stats.py:1186`) and `jev_questions.py:gate2_watchdog()` (`:1251`, max `2` extensions before `NEEDS_USER` on `"extension_limit"` or `NEEDS_CEO` otherwise).
- Manual resume: `resume()` (`:6008`) and `_resume_nudge()` (`:5985`) determine the next role/artifact/action nudge (`blocker.json`, `review.md`, `plan.md`, `diff.patch`, `ci_failure.json`, `delivery.json`, or `task.json`).
- Git freshness: `sync_git_freshness_alerts()` respects `FACTORY_GIT_AUTO_PULL` (default `"1"`) and `FACTORY_GIT_FRESHNESS_OFFLINE_ALERT_THRESHOLD` (default `"3"`), kicked by `_maybe_kick_git_freshness_async()` on `FACTORY_GIT_FRESHNESS_INTERVAL_S` (default `"900"`s on Master/standalone, `"1800"`s on workers via `FACTORY_GIT_FRESHNESS_WORKER_INTERVAL_S`, with startup stagger `180`s Master / `300–899`s worker and `120`s Beads-sync deferral).
- Wake relay dedupe: `_relayed_fleet_wake_keys` (`:1612`) is seeded on startup by `_load_relayed_fleet_wake_keys()` (`:1983`) from `fleet_ceo_wake` events after the latest `ceo_session_epoch` event ID.

### Durable State (`state.db` & `.factory/` Artifacts)

- `factory/.config/factory/lib/ledger.py` defines 23 SQLite tables: `lanes` (`:27`), `locks` (`:69`), `events` (`:75`), `agent_tasks` (`:85`), `token_usage` (`:101`), `pipeline_changes` (`:122`), `advisor_runs` (`:134`), `releases` (`:149`), `skill_observations` (`:184`), `skill_attempt_totals` (`:215`), `skill_evaluations` (`:237`), `alerts` (`:267`), `llm_provider_health` (`:286`), `kube_watch_items` (`:295`), `agy_watch_items` (`:314`), `agy_startup_errors` (`:330`), `jev_watch_items` (`:357`), `thinker_watch_items` (`:372`), `proactive_triage` (`:394`), `proactive_proposals` (`:408`), `wiki_queue` (`:432`), `permission_requests` (`:449`), and `portfolio_sync_runs` (`:474`).
- `watch.lock` sits beside `state.db` (`ledger.py:watch_lock_path`, `:5700`; `acquire_watch_lock`, `:5721`). `proactive-beads-sync.lock` and `proactive-beads-sync.json` also sit in `state_dir` (`controller.py:4319-4320`), outside `.beads/`.
- Verified `.factory/` artifacts in worktrees: `task.json`, `plan.md`, `progress.json`, `diff.patch`, `checks.json`, `candidate.json`, `preflight.json`, `review.md`, `delivery.json`, `ci_failure.json`, `closeout.json`, `wiki_delta.json`, `blocker.json`, `intake_questions.json`, `hq_approved.json`, `bead_closed.json`, `cleanup_audit.json`, `operator_decision.json`, and `pane-settings.json` (plus internal artifacts such as `adversarial.md`, `checks_rejected.json`, `gate4.json`, `review_submission.json`, and `pr_body.md`).
- Valid lane statuses: `RUN`, `NEEDS_USER`, `NEEDS_CEO`, `CLEANED`, `DONE`, `CANCELLED`, `AWAIT_INTAKE`, `BLOCKED_LANE`, `HELD`, `WAIT_WIKI_LOCK`.
- Existing `pipeline_meta` keys (in `pipeline_meta_json`, `ledger.py:60`) include `hold`, `sessions`, `brain_model`, `brain_effort`, `startup_intake_pending`, `startup_blocked_panes`, `startup_bootstrap_pending`, `startup_recovery_attempts`, and retry trackers.

### Releases, Git & Dolt Resilience

- `releases.py`: `ReleaseRecord` persists `deploy_pid` and `deploy_log_path` (`ledger.py:169-170`). `ReleaseWatcher.tick_all()` (`releases.py:3272`) ticks `post_merge_ci`, `await_deploy_approval`, `watching_autodeploy`, `deploying`, `verifying_rollout`, `deploy_failed`, and `rollout_failed`.
  - **PID-recycling gap:** `_pid_alive()` (`releases.py:1511`) only checks `os.kill(pid, 0)` with no boot-ID check. After a hard reboot, an unrelated process reusing `deploy_pid` can cause `_tick_deploying()` (`:2559`) to believe an interrupted `bump-image.sh` run is still alive.
  - `_parse_bump_log()` (`releases.py:1521`) can already recover `(pr_num, pr_url, merge_sha)` from a partial `deploy_log_path` using `git rev-parse --verify`.
- `git_freshness.py`: `probe_local_repo_freshness()` (`:716`, default `fetch=False`, `fetch_timeout=15.0`) and `auto_pull_repo()` (`:992`, default `timeout=20.0`).
- `beads.py` & `fleet.py`: `sync_fleet_beads()` (`fleet.py:2710`) enforces Dolt pull-before-push safety; `beads.py:_repo_bd_lock()` (`:305`) uses re-entrant advisory `fcntl` locks (`bd-{sha1[:16]}.lock`) outside `<repo>/.beads/`.

## 3. Auto-Recovery vs. Stuck / Lost-State Matrix

| Component / Subsystem | What Auto-Recovers Today | What Stays Stuck or Loses State | Root Cause (Code Reference) |
| --- | --- | --- | --- |
| HQ panes (`ceo`, `proactive`, `watch`, `beads-watch`, `stats --watch`, `decisions`, `deployments`) | `factory-watch.service` restarts via systemd (`Restart=always`). `ceo` and `proactive` resume via Herdr (`resume_agents_on_restore = true`) or `restore_agents()` if dropped to shell. `up()` recovers missing `ceo` and backfills panes when `len(panes) < 4`. | Bare-shell `beads-watch` / `stats --watch` panes in a 4-pane HQ stay dead. `factory-decisions` and `factory-deployments` workspaces are not checked by `up()` or revived if their TUI exits to a shell. No `factory-hq-space.service` exists to rebuild Master HQ on boot. | `up()` early return on `existing_hq` (`controller.py:4850-4926`); `_ensure_beads_pane()` / `_ensure_stats_pane()` skip `len(panes) >= 4` (`:2796, :2830`); `up_decisions()` (`:3114`) & `up_deployments()` (`:3189`) return `"already_running"` without shell check. |
| Running local lanes (`orch` / `brain` / `build`) | `lanes` rows in `state.db`, git worktrees, dirty edits, and `.factory/` artifacts persist. Herdr/OSC 7577 and `restore_agents()` restore agent TUIs to idle prompts with session IDs. | All role panes wake `idle` with zero auto-resume. Killed background shell tasks (`task-91`) and killed `invoke_subagent` calls disappear silently. Watchdog delays 300s + up to 2 Gate 2 extensions, then escalates to `NEEDS_CEO`/`NEEDS_USER`. | `_lane_idle_since` and `_lane_intake_seen_working` are in-memory (`controller.py:1581, 1583`); `restore_agents()` (`:12769`) never sends a resume nudge; no `boot_id` check triggers post-reboot recovery; `gate2_watchdog()` (`jev_questions.py:1251`) escalates after 2 extensions. |
| Interrupted git fetch/push, Dolt sync, Forgejo & release checks | `state.db` `releases` rows and `deploy_log_path` persist; `_parse_bump_log()` recovers PR/merge SHA if already logged; `proactive-beads-sync.json` persists periodic sync throttle; `_repo_bd_lock` releases automatically on OS crash; `_maybe_kick_git_freshness_async()` staggers startup (`180s` Master / `300–899s` worker) and defers around Beads sync (`120s`). | Other watchers still start without a network gate; interrupted `deploy_pid` risks PID-recycling false-alive; stale `locks` rows or crashed `.git/index.lock` files block future work until manually inspected. | `factory-watch.service` lacks network gate; `_pid_alive()` (`releases.py:1511`) lacks boot-ID guard; `locks` table (`ledger.py:69`) has no boot scoping. |
| Worker reconnect & pending CEO / proactive wake packets | Remote worker lanes (`archlinux`) run unaffected. Worker `ceo_wake_pending` persists in worker `state.db` and retries via `_rehydrate_pending_ceo_wakes()` (`:7010`). Master `_poll_fleet_master()` (`:14422`) resumes polling every 20s and seeds `_relayed_fleet_wake_keys` from `fleet_ceo_wake` events after the latest `ceo_session_epoch`. | In-flight `proactive` subagent digests (e.g., `kube-4w2i9`) vanish without re-queue. If a `ceo_session_epoch` event is written during boot/rotation before worker snapshots settle, prior `fleet_ceo_wake` keys fall behind the epoch cutoff and could be re-enqueued once. | `proactive_triage` (`ledger.py:394`) has no in-flight digest claim/completion tracking keyed by boot; `_load_relayed_fleet_wake_keys()` (`controller.py:1983`) slices strictly at `event.id > epoch_id`. |

## 4. Proposed Minimal Idempotent Recovery Architecture

### Boot Detection (`boot_id`)

Distinguish a **host reboot** from a normal **`watch` restart or hot-reload**:

- Read `/proc/sys/kernel/random/boot_id` (falling back to boot timestamp from `uptime -s` / `/proc/stat` `btime` on non-Linux hosts).
- **Proposed:** Persist `last_boot_id` and `last_recovered_boot_id` in a lightweight `runtime_meta` KV table in `state.db` (or `<state_dir>/boot_state.json`, recording a `host_boot_detected` ledger event).
- When `current_boot_id == last_boot_id` (routine `factory-watch.service` restart or code upgrade): **do not** run boot lane-resume prompts.
- When `current_boot_id != last_boot_id`: trigger the bounded, idempotent boot reconciliation sequence once for that boot ID.

### Unified Entry Point (**Proposed:** `factory-ctl recover` + `watch` Startup Hook)

Add a single idempotent reconciliation primitive:

```bash
factory-ctl recover [--dry-run] [--boot] [--lane <lane_id>] [--skip-network-wait] [--json]
```

Invoke it automatically from `watch` startup (and optionally from a **Proposed** `factory-hq-space.service` mirroring `factory-worker-space.service` with `--if-master`) whenever `current_boot_id != last_boot_id` and `FACTORY_AUTO_RECOVER_ON_BOOT != "0"` (**Proposed** kill switch, default enabled).

Execute five ordered steps:

1. **Stale Lock & PID Hygiene**
   - Clear host-scoped `locks` rows from prior boots (e.g., `hq_rotate:*` or same-host `wiki_lock` rows whose recorded boot ID differs from `current_boot_id`).
   - **Proposed:** Store `deploy_boot_id` alongside `deploy_pid` on `releases` rows. For any active release with `status == "deploying"` and `deploy_boot_id != current_boot_id`, do **not** trust `os.kill(deploy_pid, 0)`: parse `deploy_log_path` via `_parse_bump_log()` first, transitioning to `verifying_rollout` if a merge SHA is already present or to safe re-check/`deploy_failed` escalation if interrupted mid-script.
   - Audit `.git/index.lock` inside active lane worktrees (report and skip those lanes; never blindly delete without confirming no live `git` process holds the lock).
2. **HQ Workspace & Pane Reconciliation**
   - Ensure `factory-hq` (`ceo`, `watch`, `beads-watch`, `stats --watch`), `factory-proactive` (when enabled), `factory-decisions` (when configured), and `factory-deployments` (when active releases exist) exist.
   - Fix `up()` early return on `existing_hq` and revive bare-shell TUI panes (`pane_is_shell(pid)`) in place without disrupting live TUIs or spawning duplicate panes.
3. **Network / Mesh Readiness Gate (Boot Grace)**
   - Before kicking `git_freshness`, `proactive`, `kube_watch`, or `releases` remote checks after a reboot, wait/defer up to **Proposed** `FACTORY_BOOT_NETWORK_GRACE_SECONDS` (default `60`s), polling DNS/TCP reachability (or Tailscale status and Forgejo SSH port with a short connect timeout).
   - Suppress transient fetch/auto-pull alerts (`sync_git_freshness_alerts()`) during the grace window so post-reboot noise like `alert-100b23a17c8c` and `alert-f1651f1b0409` disappears without masking real prolonged outages after grace expires.
4. **Safe In-Flight `RUN` Lane Recovery**
   - Wait for `restore_agents()` / Herdr session restore and AGY bootstrap readiness (`_pane_agy_bootstrap_status()` with `model_mismatch == False`).
   - Evaluate each eligible local `RUN` lane using the guardrails and stage matrix in Section 5.
   - Record a durable once-per-boot marker (**Proposed:** `lane_boot_recovery` event + `pipeline_meta["last_recovered_boot_id"] = current_boot_id`) so retries or overlapping `recover` runs never double-prompt.
5. **Consolidated Post-Boot Digest & Worker Reconnect**
   - Run `_rehydrate_pending_ceo_wakes()` and a synchronous `_poll_fleet_master(force=True)` once network grace clears.
   - Trigger one bounded proactive re-triage pass for interrupted digests (Section 6).
   - Emit **one** compact boot-recovery summary event/CEO packet listing recovered lanes, skipped/held lanes, stale locks cleared, and any lanes escalated for attention instead of `N` separate stale-idle alerts.

## 5. Safe Heuristics for Resuming Idle `RUN` Lanes

### Hard Do-Not-Touch Guardrails (Skip Automatically)

Skip any lane immediately if **any** of the following holds:

- `lane.status != "RUN"` (`HELD`, `NEEDS_USER`, `NEEDS_CEO`, `AWAIT_INTAKE`, `BLOCKED_LANE`, `WAIT_WIKI_LOCK`, `DONE`, `CLEANED`, `CANCELLED`).
- Any blocking artifact exists in `<worktree>/.factory/`: `blocker.json`, `intake_questions.json`, or `operator_decision.json`.
- Any opt-out or hold metadata is set: `pipeline_meta["hold"]`, `pipeline_meta["startup_intake_pending"]`, or **Proposed** `pipeline_meta["no_auto_recover"]`.
- Any role pane is currently `working` or `blocked` (never interrupt active work or a permission prompt).
- Already recovered for this boot (`pipeline_meta["last_recovered_boot_id"] == current_boot_id`), or `FACTORY_AUTO_RECOVER_ON_BOOT == "0"`.
- Worktree path is missing or contains a non-stale / ambiguous `.git/index.lock`.

### Stage-by-Stage Artifact & Git Inspection Decision Table

| Stage | Artifact / Git Pre-Check (Run Before Prompting) | Action When Safe to Resume |
| --- | --- | --- |
| `plan` | If `plan.md` exists -> run `process_lane()` / `advance` (no prompt). If `intake_questions.json` or `blocker.json` exists -> skip. | Send reboot-aware prompt to `brain` (2-pane) or `orch` (3-pane): re-read `.factory/task.json`, recover lost intake/subagent context, write `.factory/plan.md` without duplicating external writes. |
| `implement` | If `candidate.json` + `diff.patch` + green `checks.json` match current `git diff` (candidate already frozen) -> run `process_lane()` / `advance`. Else inspect `git status --porcelain`, `git diff --stat`, and `.factory/progress.json`. | Send reboot-aware prompt to `build`: inspect dirty edits first (do not blindly re-apply), check `review.md` if `repair_rounds > 0`, re-run verification commands (covering killed tasks like `task-91`), and freeze candidate. |
| `review` | If `review.md` already exists for the current `candidate.json` `candidate_sha256` -> run `process_lane()` / `advance`. | Send reboot-aware prompt to `brain` referencing `.factory/preflight.json` and `.factory/diff.patch` (read-only verification, inherently idempotent). |
| `deliver` (side-effecting) | If `delivery.json` records `status: "delivered"` or `"pushed_branch"` -> run `process_lane()` / `advance`. Inspect `git status`, `git log origin/<default>..HEAD`, and open PR state before prompting. | **Extra caution:** send read-only-first recovery prompt to `build` to inspect local vs remote state before pushing. If `local_squash` / `origin/<default>` state is ambiguous or partially merged, **fail closed to `NEEDS_CEO`** rather than re-running push/merge blindly. |
| `closeout` (side-effecting) | If `closeout.json` exists -> run `process_lane()` / `advance`. Check `wiki_queue` for already-enqueued `wiki_delta.json` entries. | Tell `brain` to verify Honcho readback (`honcho_context`/`honcho_search`) and write `closeout.json` without re-enqueuing duplicate wiki deltas. |

### Distinguishing Killed Background Task vs. Intentional Wait

| Signal Combination | Classification | Action |
| --- | --- | --- |
| `current_boot_id != last_boot_id` + `lane.status == "RUN"` + no `blocker.json`/`intake_questions.json`/`hold` + all panes `idle` (optionally corroborated by `progress.json` timestamp `< boot_time` or open `agent_tasks` with `started_at < boot_time`) | Killed turn / killed background task or subagent | Auto-resume **once** per boot with reboot-aware prompt |
| `current_boot_id == last_boot_id` (normal `watch` restart) | Not a reboot | Do **not** auto-prompt; keep standard watchdog |
| `status != "RUN"`, or `intake_questions.json` / `blocker.json` / `hold` present, or user interaction occurred after `boot_time` | Intentional pause / human wait | Never auto-prompt |

### Reboot-Aware Recovery Prompt Template (**Proposed**)

Distinct from cold `_resume_nudge()` (`controller.py:5985`), prefix every post-reboot prompt with the boot context and side-effect warning:

```text
[REBOOT RECOVERY boot=<short_boot_id>] Host reboot interrupted your previous turn
(any subagents or background shell tasks were killed).
Before continuing stage `<stage>`:
1. Inspect `git status`, `git diff --stat`, and `.factory/` artifacts (`task.json`, `plan.md`, `progress.json`, `review.md`, `delivery.json`, `closeout.json`).
2. Do NOT duplicate already-completed edits, pushes, PRs, or wiki/Honcho writes.
3. Resume `<next_action>` and verify required checks before advancing.
```

## 6. HQ Singletons, Proactive Digests & Fleet Reconnect Resilience

- **Master HQ Workspace & Non-Agent Panes:** Add **Proposed** `factory-hq-space.service` (`--if-master`, mirroring `factory-worker-space.service` with `After=default.target factory-watch.service` and `Wants=factory-watch.service`), and extend `up()`, `up_decisions()`, and `up_deployments()` so bare-shell `beads-watch`, `stats --watch`, `decide --watch`, and `deployments --watch` panes are revived in place without splitting duplicates.
- **Proactive Coordinator & Killed Subagents:** `proactive_triage` (`ledger.py:394`) and `proactive_proposals` (`ledger.py:408`) are already durable in SQLite. Add **Proposed** in-flight batch tracking (e.g., `proactive_digest_dispatched` / `proactive_digest_completed` events carrying `boot_id`, or a lightweight `proactive_batches` table). On boot, if the latest dispatched digest has no completion event and `proactive` woke up `idle`, clear the stale in-flight claim so the next post-grace `proactive` tick re-evaluates only untriaged items (such as `kube-4w2i9`) without creating duplicate lanes.
- **CEO Singleton:** Keep native session continuity via `--resume` (`build_agy_resume_args()`), wait for worker polling and network grace to settle, replay pending `ceo_wake_pending` packets, and deliver **one** consolidated boot-recovery summary rather than firing individual stale-idle wakes.
- **Workers & Wake Relay Dedupe:** Remote workers remain resilient because `ceo_wake_pending` persists locally and `_poll_fleet_master()` re-fetches snapshots every `20.0`s. Master already reconstructs `_relayed_fleet_wake_keys` from `fleet_ceo_wake` events (`controller.py:1983`). To eliminate the remaining edge case where a `ceo_session_epoch` event emitted during boot/rotation cuts off older `fleet_ceo_wake` rows, deduplicate against `fleet_ceo_wake` keys within a bounded time window (or persist relayed keys independently of `ceo_session_epoch` in **Proposed** `runtime_meta`/event query) so a rebooted Master neither drops nor double-dispatches worker wakes.

## 7. Immediate Operator Runbook (Current Behavior Before Implementation)

Use these read-first checks after a `bay-claw` reboot until P1–P2 ship:

1. **Confirm `watch` service and HQ state:**

   ```bash
   systemctl --user status factory-watch.service
   factory-ctl status --active-only
   factory-ctl agents
   ```

2. **Inspect post-reboot transient alerts and active releases:**

   ```bash
   factory-ctl alert list
   factory-ctl release list --active-only
   ```

   Acknowledge purely transient post-reboot fetch/auto-pull alerts only after verifying network and Forgejo SSH are back:

   ```bash
   factory-ctl alert ack --id <alert_id>
   ```

3. **Check whether any in-flight `RUN` lane is genuinely idle vs. blocked:**
   For each idle `RUN` lane (e.g., `dotfiles-17i`, `kube-lvl47-kube-4w2i9`), inspect its worktree **before** resuming:

   ```bash
   git -C <worktree_path> status --short
   ls -la <worktree_path>/.factory
   ```

   If no `blocker.json` or `intake_questions.json` exists and no pane is `working`/`blocked`, resume explicitly:

   ```bash
   factory-ctl resume <lane_id> --no-focus
   ```

   If a dead agent pane dropped to a bare shell, restore it first:

   ```bash
   factory-ctl restore
   ```

4. **Check proactive and worker status:**

   ```bash
   factory-ctl proactive status
   factory-ctl fleet status
   ```

   If `factory-hq` lost a non-agent TUI pane (`beads-watch`, `stats --watch`), restart it inside that pane manually (`factory-ctl beads-watch` or `factory-ctl stats --watch`) until P2 pane revival ships.

## 8. Follow-Up Implementation Bead Breakdown

| Priority | Bead Scope | Target Files | Verification / Tests | Deps | Risk & Rollback |
| --- | --- | --- | --- | --- | --- |
| **P1** | Boot detection (`boot_id`), **Proposed** `factory-ctl recover --dry-run`, watch boot network grace gate, stale host `locks` hygiene, and `releases.py` `deploy_boot_id` PID-recycling guard | `ledger.py`, `releases.py`, `controller.py`, `factory-ctl` | Unit tests for `boot_id` change vs `watch` reload, grace-window alert suppression, stale `deploy_boot_id` log parsing (`_parse_bump_log`), and `--dry-run` zero-mutation guarantee | None | Low risk; gate grace window and boot recovery behind `FACTORY_BOOT_NETWORK_GRACE_SECONDS` and `FACTORY_AUTO_RECOVER_ON_BOOT=0`. Rollback disables auto-hook while keeping manual `recover --dry-run`. |
| **P1** | Safe boot-aware auto-resume for idle `RUN` lanes (guardrails, artifact/git inspection table, reboot-aware prompt template, once-per-boot marker, kill switch) | `controller.py` | Unit tests covering every stage (`plan`, `implement`, `review`, `deliver` fail-closed on ambiguous `local_squash`, `closeout`), skip guardrails (`HELD`, `NEEDS_USER`, `AWAIT_INTAKE`, `blocker.json`, `intake_questions.json`, `working`/`blocked`), and idempotency on double tick | P1 boot detection | Medium risk (could double-prompt or re-run side effects if guardrails regress). Mitigated by strict `boot_id` gate, once-per-boot `pipeline_meta`, read-only-first `deliver` prompt, and fail-closed `NEEDS_CEO`. |
| **P2** | Master HQ space & non-agent TUI pane revival (**Proposed** `factory-hq-space.service`, fix `up()` early return on `existing_hq`, revive bare-shell `beads-watch`/`stats --watch`/`decisions`/`deployments` panes, wire `_ensure_factory_systemd_units`) | `factory/.config/systemd/user/factory-hq-space.service`, `controller.py`, `fleet.py` | Unit tests for `existing_hq` 4-pane shell revival, `up_decisions()`/`up_deployments()` shell revival, and Master vs Worker unit selection in `_ensure_factory_systemd_units` | P1 (optional) | Low risk; must verify live `loginctl` linger and `herdr-core`/`herdr-app` boot ordering on `bay-claw` before enabling unit globally. Rollback: `systemctl --user disable factory-hq-space.service`. |
| **P2** | Proactive in-flight digest/subagent boot reconciliation & consolidated CEO boot summary | `controller.py`, `proactive.py`, `ledger.py` | Unit tests simulating killed proactive subagent between dispatch and completion -> next post-grace tick re-evaluates only untriaged items without duplicate lane spawn; single CEO summary packet emitted | P1 boot detection | Low-medium risk; stale claim cleanup must never clear active `proactive_triage` completed/spawned rows. |
| **P3** | Worker wake relay restart dedupe hardening (decouple from `ceo_session_epoch` cutoff) & offline reboot-simulation harness | `controller.py`, `tests/test_factory_reboot_recovery.py` | End-to-end simulated reboot test suite covering HQ singletons, `dotfiles-17i`-style killed bg task, `kube-4w2i9`-style killed intake subagent, grace-window timeouts, and Master restart with pending worker wakes | P1 + P2 | Low risk; test-only harness plus narrow dedupe query fix. Rollback restores previous `_load_relayed_fleet_wake_keys()` filter. |
