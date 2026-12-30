# AGENTS.md

## Repository map

- Most top-level tool directories are GNU Stow packages for user configuration. See `README.md` for the package list and exceptions.
- `pi/`, `codex/`, and the other agent packages hold harness configuration; see `AGENT-INSTALL.md` for setup.
- `claude-mods/` contains Claude Code plugins, loaded in place rather than stowed.

## Repository Commands

### Local validation

- From the repository root, run `python3 validate.py` for all supported local checks, or pass one or more of `stow`, `lua`, `claude`, `herdr`, and `skills` to run a subset.
- Requires Python 3 and, for the selected checks, GNU Stow, StyLua, Claude Code, or Herdr respectively. The Stow check uses a temporary target and does not detect conflicts in your home directory. See `README.md` under Local validation for coverage.

### Configuration Management
- `stow <directory>` - Apply symlinks for specific configuration
- `stow -D <directory>` - Remove symlinks
- `stow */` - Apply all dotfiles to home directory
- `stow -R openclaude claude-skills git` - link the Claude Code packages into `~/.claude` and the git ignore into `~/.config/git` (plain stow, no wrapper script)
- `stow -R --no-folding agy` - link `agy` statusline, `osc7577.py`, `agy_proxy.py`, and global plugins (`honcho/`, `workflow/`) into `~/.gemini/` without folding runtime directories; `workflow/rules/AGENTS.md` enforces proactive subagent delegation (`invoke_subagent` / `run_workflow`, Helium-only — never Hydrogen or `flash`/`flash_lite`) and standing user-out-of-loop closeout across all AGY chats, and `workflow/hooks.json` + `workflow/model_guard.py` enforce a global `PreToolUse` rewrite guard redirecting Hydrogen/`flash`/`flash_lite` calls on `invoke_subagent`/`swarm`/`run_workflow` to `Gemini Helium`
- `stow -R --no-folding factory` - link the Workday Herdr Agent Factory into `~/.config/factory/` and `~/.local/bin/` without folding directories; `factory-ctl up` creates the 4-pane 2x2 `factory-hq` layout (`ceo`, `factory-ctl watch`, `factory-ctl stats --watch`, `factory-ctl beads-watch` with Dash/Beads/Stats/Lanes/Graphs/Releases/Skills tabs; Dash (key `0`, default via `--tab`) is the attention queue + KPIs + pipeline/backlog/releases/activity overview; Skills (key `6`) renders read-only skill telemetry and Tier 1–3 evals), `factory-ctl up --worker` starts a headless single-pane worker watch workspace that relays CEO wake packets to the Master HQ, `factory-ctl fleet {init,status,snapshot,agents,sync-beads,sync-dotfiles,clone-repo,capabilities}` and `factory-ctl --on <machine> ...` manage Federated Master HQ, cross-node dotfiles pull+apply, and cross-node agent visibility across connected `hc` machines over SSH (with headless `herdr-core` `doc.get`/`doc.set` layout fallback when `herdr-app` GUI is closed on the host, while preserving full standalone localhost pipelines when offline), `factory-ctl proactive {init,up,status,tick,pause,resume}` runs the Herdr-orchestrated proactive triage & bounded auto-spawn coordinator (`factory-proactive` space, `propose_and_labeled` default with kill switch, worker-first routing with capability-gated Master HQ fallback when 0 workers are online, resource-aware heavy-build worker routing via `heavy_build_routing`/`build_node_rules` with DRM/Intel QSV capability probing and steal protection against `master_spawn_policy == "always"`, plus fail-open throttled periodic fleet Beads sync via `proactive.json` `beads_sync_interval_s` default `900`s / `0` disables / `FACTORY_PROACTIVE_BEADS_SYNC_INTERVAL_S` / `--beads-sync-interval` and single targeted `fleet sync-beads --repo <name>` missing-issue retry on spawn; see `docs/factory-fleet-beads-sync.md` and `docs/factory-build-routing.md`), `factory-ctl kube-watch {init,status,tick,verify,pause,resume}` polls `bay`/`vas` Alertmanager (`kubectl get --raw`, with optional per-cluster `alertmanager_clusters` kubeconfig/context overrides provisioned by `factory-alert-reader-kubeconfig`; see `docs/factory-kube-watch-alert-reader.md`), `cve-triage.py`, and Forgejo strict-merge2 Renovate PRs with SQLite fingerprint dedupe, Jev Gates 8–9 (`kube_alert_triage`/`renovate_pr_safety`, active-by-default), and `FlashRouter` (`opencode-go/deepseek-v4.1-flash` -> `deepseek/deepseek-flash` -> deterministic fail-closed + circuit breaker), `factory-ctl agy-smoke [--skip-network] [--json]` and `factory-ctl agy-watch {init,status,tick,pause,resume}` run deterministic AGY CLI compatibility checks (version, `--help` flags/subcommands vs `osc7577.py`, `agy models`, isolated headless `--no-server --print` + `PreInvocation` hook + `--log-file` bootstrap markers), poll `antigravity.google/api/releases.json` + local/fleet `agy --version`, and file SQLite-deduped `dotfiles` beads (auto-labeled `auto-factory` in `auto_fix` mode so `proactive` auto-spawns fix lanes), `factory-ctl thinker-watch {init,pause,resume,status,tick}` and `factory-ctl config thinker-watch` configure and run the Thinker queue watcher, `factory-ctl dispatcher {init,status,tick,pause,resume,list,enqueue,requeue}` and `factory-ctl config dispatcher` run the durable SQLite-backed autonomous dispatcher and multi-stage pipeline advancer inside `factory-watch.service` (see `docs/factory-auto-dispatcher.md`), `factory-ctl spawn --new "<title>" --repo <path> [--build-host auto|local|<machine>]` creates a Bead and spawns an isolated git worktree lane in one step (auto-routing heavy native/Docker/Wolfi/ffmpeg-qsv builds to high-CPU online workers and writing `.factory/task.json` `routing_hints`), `factory-ctl bead create [--auto-label-jev | --no-auto-label | --record-only | --plain]` runs optional fail-closed Jev Gate 16 (`bead_auto_label`, default off in `gates.json`, classifying into `auto_factory | propose | human_only` while honoring `proactive.json` `disabled_repos` and preserving `create/SKILL.md` record-only defaults; see `docs/factory-bead-auto-label.md`), `factory-ctl skills {inventory,collect,eval,report,tui,purge}` measures AGY skill usage and hybrid OpenCode Go Flash + factory AGY model value (opt-in via `~/.config/factory/skills.json` or `FACTORY_SKILL_TELEMETRY=1`), `factory-ctl permissions {stats,candidates,list}` aggregates interactive physical-permission prompt telemetry (`permission_requests` table) and proposes conservative `permissions.json` allowlist additions, `factory-ctl deliver-pr` handles Forgejo PR CI + squash-merge for `pr_ci` repos (with `ci-event-bridge` wakeup and slow fallback poll) and auto-captures failing job logs into `.factory/ci_failure.json`, `factory-ctl ci-wait <repo> <sha>` runs reactive `<=45s` chunked `ci-event-bridge` long-polling (`wait_seconds`) with Forgejo commit-status cross-checks (no premature green on multi-workflow PRs), `factory-ctl ci-logs` fetches redacted Forgejo Actions job summaries/logs from `ci-event-bridge` via `bay-ci-reader.kubeconfig` (`factory-alert-reader-kubeconfig renew-ci` / `factory-ci-reader-renew.timer`; zero `kubectl exec deploy/forgejo`) + optional `forgejo-runners` pod logs on demand, `factory-ctl progress` renders live `.factory/progress.json` or Ansible rolling-upgrade logs and feeds sidebar/TUI/progress-stall watchdog checks, Jev Gate 5 (`ci_failure`) auto-routes fixable CI regressions back to `build-<id>`, `factory-ctl release {list [--local],track,wait,deploy,skip,recheck,tick,targets,up,watch,fix,logs}`, `factory-ctl deployments {--up,--watch,--list [--local]}`, `factory-ctl config releases [--approval-reminder <s|0>] [--auto-open <true|false>]` track post-merge CI, stepwise `kube-lvl47` rollouts via `deploy-targets.json` + `kube-lvl47/deploy/auto-deploy.yaml`, and autonomous/manual persistent-fix bead + lane remediation (`auto_remediate_failures` in `releases.json`), `factory-ctl wiki {init,status,sync,search,validate,enqueue,queue,tick,drain,retry,drop}` manages the Master HQ `/home/linroot/vault/linroot-wiki-code` hub and serialized `wiki_queue` delta writer (see `docs/factory-wiki-workflow.md`), and `FACTORY_STALE_IDLE_SECONDS` sets the stale-idle threshold (default `300`s)
- `stow -R --no-folding herdr-app` - link `herdr-app` desktop config (`settings.json`, `keys.json`, `themes/catppuccin-mocha.json`, `mods/agents-plus/`, `mods/spaces-plus/`, `mods/factory-hq/`, `mods/factory-decisions/`, `mods/factory-deployments/`, `mods/toast-plus/`, `layouts/main-plus.json`) into `~/.config/herdr-app/`; `mods/factory-hq` is the visual factory-hq (Dash/Beads/Stats/Lanes/Graphs/Releases/Skills tabs, `Ctrl+A f` or the palette), `mods/factory-decisions` (`Ctrl+A d`) is the operator decisions GUI, and `mods/factory-deployments` (`Ctrl+A r`) is the deployment monitor & persistent-fix GUI fed by `factory-ctl hq-snapshot`, tested with `node --test tests/test_herdr_factory_hq.mjs tests/test_herdr_factory_mods.mjs` without folding runtime directories (`mods/`, `layouts/`, `telemetry/`, `workspace-metadata/`, socket/state files)
- Claude mods in `claude-mods/` are not stowed: `~/.claude/settings.json` names them in `env.CLAUDE_CODE_PLUGIN_DIRS`. Check one with `claude plugin validate claude-mods/<mod>` and `claude plugin test claude-mods/<mod>`
- `python3 codex/install.py` - merge private Codex settings with tracked MCP defaults, then stow `codex` and `codex-skills` without folding runtime directories
- `stow codex-skills` - link a fresh Codex skills installation into `~/.agents/skills`; use the installer to migrate old file-level links
- `stow kimi` - link the Kimi Code package into `~/.kimi-code` (global AGENTS.md; `config.toml`, `mcp.json` and credentials stay local like Codex private config)
- `python3 hermes/install.py` - apply tracked Hermes settings with `hermes config set` (local values win), link `~/.hermes/SOUL.md` after backing up a real file, stow Hermes-only skills, and enable tracked local plugins; `--check` is a dry run
- `bat cache --build` - Rebuild bat syntax highlighting themes

Everything is stowed, never copied, so an edit under `~/.config` or `~/.claude`
changes the repo file and shows up in `git status`. Stow folds per entry, which
is what keeps tools' runtime state (herdr sockets and logs, `~/.claude/projects`)
out of the repo while the config beside it is tracked.

### Neovim (Lua)
- `stylua --check .` - Lint Lua files
- `stylua .` - Format Lua files
- `nvim --headless -c "lua require('lazy').sync()" -c "qa"` - Update plugins

### Tmux
- `tmux source-file ~/.config/tmux/tmux.conf` - Reload configuration
- `~/.config/tmux/plugins/tpm/bin/install_plugins` - Install TPM plugins

### Herdr
- `herdr config check` - Validate `config.toml`
- `herdr server reload-config` - Apply config changes without restarting the server
- `herdr server agent-manifests` - Show active agent detection manifests
- `herdr server reload-agent-manifests` - Reload local agent detection manifest overrides
- `herdr --default-config` - Print the full option reference
- `herdr plugin list` - Installed plugins with their pinned commits (four: workspace-manager, reviewr, file-viewer, herdr-plus)
- `herdr plugin action list` - Action ids, needed to bind a key (`<plugin_id>.<action_id>`)
- `herdr plugin action invoke validate --plugin herdr-plugin-workspace-manager` - Validate project layouts
- `herdr plugin log list --plugin herdr-plugin-workspace-manager --limit 1` - Read plugin action output (actions are async)

Plugin configs are stowed from `herdr/.config/herdr/plugins/config/<plugin_id>/`.
workspace-manager owns worktree layout (it routes by branch name); herdr-plus
owns on-demand project start. Its `worktrees/` dir is deliberately empty — both
plugins answer `worktree.created`, and that absence is what keeps them apart.
`herdr/.config/herdr/agent-detection/agy.toml` is a local manifest override
(survives `herdr update`) detecting AGY 1.5 subagents and background tasks as
`working`, and `[ui.sidebar.spaces]` renders `$factory_perm` / `$factory_alert` / `$factory_warn`
/ `$factory_stats` workspace metadata tokens.

## Code Style Guidelines

### Lua (Neovim)
- Use 2 spaces for indentation
- Prefer single quotes for strings
- Column width: 160 characters
- Modular structure: separate core functionality from plugins
- Use `require` for module imports
- Error handling with `pcall` or `vim.validate`

### Shell (Zsh)
- Use Oh My Zsh framework conventions
- Aliases should be short and descriptive
- Export environment variables in uppercase
- Use functions for complex operations

### Configuration Files
- Follow XDG Base Directory specification
- Use Catppuccin color scheme consistently
- TOML for Alacritty, YAML for K9s, JSONC for Waybar
- Keep configurations modular and tool-specific

### General
- No inline comments unless explicitly requested
- Use semantic versioning for any versioned configs
- Maintain backward compatibility when possible
- Test changes locally before committing

## Standing User-Out-of-Loop Closeout (Dotfiles & Fleet)

Unless the user explicitly requests `local-only`, `commit-only`, `branch-only`, `PR`, `draft`, `no-push`, or `skip wiki/honcho`, any authorized implementation/fix task in `dotfiles` carries standing authorization to complete the full closeout pipeline without pausing to ask for routine confirmations:

1. **Validate locally:** Run `python3 validate.py` and the relevant `tests/` unit tests on the final edits.
2. **Commit, squash-merge, push, and clean up:** Commit on a task branch, squash-merge into `main`, push to `origin/main`, verify `origin/main` holds the squash commit, and run guarded branch/worktree cleanup.
3. **Apply locally and across fleet nodes:** Run `factory-ctl fleet sync-dotfiles` to pull `~/dotfiles` and safely re-apply stowed packages/installers locally and on every connected `hc` fleet machine (falling back to local `stow` / `install-agents.py` and `hc exec` if needed). Offline nodes are reported without failing localhost.
4. **Wiki update (`linroot-wiki-code`):** For material architecture, workflow, config, or bugfix changes, read compact `RW/index.md` (`Topics`/`Entities`/`Synthesis`) and use `factory-ctl wiki search <query>` instead of reading full `RW/sources-index.md`, then update `/home/linroot/vault/linroot-wiki-code/RW/` (`RW/sources/...`, `RW/raw-evidence/...`, relevant `RW/topics/...`, `RW/index.md`, `RW/log.md` per `SCHEMA.md`, never `RO/`), lint, commit, push, and verify remote SHA (or run `factory-ctl wiki enqueue` from worker lanes). For routine image, chart, or telemetry bumps, use lightweight topic-only `kind="bump"` deltas (omitting `source_page`/`raw_evidence` unless an incident or architecture change occurred).
5. **Honcho memory (`honcho`):** Persist verified durable facts, constraints, or procedures to the repo peer (`dotfiles`) via `honcho_conclude` / `honcho_publish` and verify with readback before reporting saved. Never store secrets, raw transcripts, or unverified claims.

### Pi Team release notes (standing wiki authorization)

The standing wiki authorization above also covers Pi Team release notes in `RW/sources/pi-team-review-continuation-2026-11-26.md`, scoped `RW/raw-evidence/pi-team-*.md` receipts, and `RW/index.md` / `RW/log.md` at shared closeout after verifying material changes on `origin/main`. A local candidate, CI notification, watcher, or dispatcher tick is not a trigger.

## Merging and cleanup

An unqualified `push` or `commit and push` includes local squash integration
into `main` and pushing that result. Explicit branch-only pushes and PR
requests retain their requested scope.

This repo has no CI, intentionally: that is its validation policy for the
merged-task cleanup rule. Validate locally (stow dry run, `claude plugin
validate`/`test` for a mod), squash-merge the task branch into `main` and push.
Once `origin/main` is fetched and holds the squash commit, delete the task
branch (exact-SHA guarded, remote with a lease) at once; do not wait for CI.
Branches that are not the task's merged branch stay.

### Post-merge release verification (factory deploy targets)
- Completing a factory deliver lane or merge on a repository with release targets (`deploy-targets.json` / `kube-lvl47` stages) MUST treat production deployment as the final delivery step unless the user explicitly asked for `local-only`, `branch-only`, `PR`, or `no-deploy`: Factory lanes automatically hold `DONE` approval, Bead closure, and cleanup until the tracked release reaches `deployed` (or is superseded by a newer `deployed` release / explicitly skipped via `factory-ctl release skip` or `approve-done --skip-deploy`), and interactive merges MUST run `factory-ctl release track <repo> <merged_sha> --tick` and `factory-ctl release wait <repo>` until `deployed` or explicitly `await_deploy_approval` (`stage_on_hold` / risk gate). Never claim a change is deployed when the release is still in-flight or paused for approval.
