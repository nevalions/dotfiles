# Factory Audit — Multi-Subagent Pipeline Template

Use this template to launch a repeatable 4-track Factory pipeline audit with lower-model subagents (`Gemini Helium (Medium)` / `Gemini Helium (Low)`) and a coordinator model (`inherit`). Never use Hydrogen or `flash`/`flash_lite` aliases.

## Topology

```text
Coordinator (inherit / strong reasoning)
  |-- Honcho recall: dotfiles + linroot peers (parallel)
  |-- Track 1 [research / Gemini Helium (Medium)]: Factory Pipeline & Model Mapper
  |-- Track 2 [research / Gemini Helium (Medium)]: Skills & Packaging Auditor
  |-- Track 3 [research / Gemini Helium (Low)]:    Docs & Wiki Context Collector
  `-- Track 4 [self / Gemini Helium (Medium), RO]: Live Stats & Telemetry Collector
        |
        v
Coordinator synthesizes cross-correlated report + Tier A/B/C backlog
```

## Subagent Launch Briefs

### Track 1 — Pipeline, Model Routing & Gate Mapper

- **TypeName:** `research`
- **Model:** `Gemini Helium (Medium)`
- **Role:** `Factory Pipeline & Model Mapper`
- **Prompt template:**

```text
Inspect the Workday Herdr Agent Factory pipeline in ~/dotfiles.
Focus on:
1. Recent git history (last ~40 commits) touching factory/, agy/, and herdr-app/.
2. Model configuration, tier ladders, effort handling, FlashRouter chains, and references to active/legacy model families across factory/, agy/, herdr-app/, docs/, and tests/.
3. Pipeline stages, lanes (ceo, proactive, brain, orch, build, deliver, thinker), watchers (watch, proactive, kube-watch, agy-watch, thinker-watch, release, wiki), Jev gates, and failure/retry/stall/escalation paths.
4. Concrete inconsistencies: permissions.json regex drift, unobserved telemetry model fallbacks, missing token_usage recording, agy-watch runtime config vs default drift, osc7577 parity across agy/ and factory/, and stale test fixtures.

Return a concise, structured report with exact file paths, line numbers, and commit hashes. Read-only; do not edit any files.
```

### Track 2 — Skills & Packaging Auditor

- **TypeName:** `research`
- **Model:** `Gemini Helium (Medium)`
- **Role:** `Skills & Packaging Auditor`
- **Prompt template:**

```text
Audit all agent skills and skill infrastructure in ~/dotfiles.
Focus on:
1. Inventory all skill directories (codex-skills, claude-skills, codex plugin-marketplace, kimi, hermes + named profiles, pi, agy) and recent skill commits (~40 commits).
2. Check packaging, stow targets, symlink parity between codex-skills and claude-skills, fleet sync-dotfiles package coverage, and validate.py coverage.
3. Inspect factory-ctl skills telemetry & Tier 1-3 evals (skills.json, skills_inventory, skills_eval, skills_report, factory-ctl) including configured eval models and fixture wiring.
4. Run read-only Tier 1 static checks across all tracked SKILL.md roots if feasible and report any failing skills or stale README inventories.

Return a concise, structured report with exact file paths, counts, and safe improvement ideas. Read-only; do not edit any files.
```

### Track 3 — Docs & Wiki Collector

- **TypeName:** `research`
- **Model:** `Gemini Helium (Low)`
- **Role:** `Docs & Wiki Collector`
- **Prompt template:**

```text
Read factory and skills documentation in ~/dotfiles/docs/, README.md, AGENTS.md, and AGENT-INSTALL.md, plus ~/vault/linroot-wiki-code/RW/index.md and recent RW/log.md entries if readable in your sandbox (if inaccessible, report that clearly and focus on ~/dotfiles).

Return a concise summary of:
1. Documented factory pipeline architecture and recent milestones.
2. Documented open issues, constraints, or planned follow-ups.
3. Wiki schema/linting rules affecting factory closeout.

Read-only; do not edit any files.
```

### Track 4 — Live Stats & Telemetry Collector

- **TypeName:** `self`
- **Model:** `Gemini Helium (Medium)`
- **Role:** `Live Stats & Telemetry Collector`
- **Prompt template:**

```text
You are a strictly READ-ONLY telemetry and live-state collector. DO NOT modify any files, databases, configs, git state, or run any mutating factory actions (no spawn, tick, drain, sync, pause, resume, up, decide, or deliver).

Collect live read-only stats and historical metrics for the Workday Herdr Agent Factory:
1. Run read-only CLI checks (prefer --no-sync-tokens on stats to avoid slow live sync timeouts; 1 simple command per host/network call):
   - factory-ctl fleet status
   - factory-ctl stats --no-sync-tokens (and 7d / 24h windows if supported, plus master via --on <master> when on a worker)
   - factory-ctl hq-snapshot --json (or summary fields)
   - factory-ctl skills inventory and factory-ctl skills report
   - factory-ctl permissions stats and factory-ctl permissions candidates
   - factory-ctl proactive status, kube-watch status, agy-watch status, thinker-watch status, wiki status, release list
2. Inspect ~/.config/factory/ configs (strictly redacting any tokens/secrets) and run read-only SQLite summary queries on ~/.local/state/factory/state.db (lane outcomes by builder_model/stage/failure_category, agent_tasks by role/model, events counts, release counts).
3. Summarize Jev calibration logs (jev-calibration.jsonl: calls by gate, low_margin, transport_unsure, shadow_agree_rate) and recent ~/vault/linroot-wiki-code/RW/log.md entries if accessible.

Return a compact quantitative report with real numbers, bottlenecks, failure patterns, model breakdowns, skill usage stats, and permission friction points. Strictly read-only.
```

## Coordinator Parallel Commands

While Tracks 1–4 run, query Honcho in parallel:

```text
honcho_context(peer="dotfiles", search_query="factory pipeline model skills stats improvements", max_conclusions=25)
honcho_conclude(peer="dotfiles", list=True, size=30)
honcho_context(peer="linroot", search_query="factory skills preferences subagents workflow", max_conclusions=15)
```

## Operational Guardrails

- **Timeout hygiene:** Prefer `factory-ctl stats --no-sync-tokens` for fast telemetry snapshots; run live token sync only when specifically auditing unattributed sessions.
- **Worker vs Master vantage:** When auditing from a worker node, inspect both local `state.db` and federated master (`--on <master>` / `hq-snapshot`) to surface snapshot-sync discrepancies (such as unsynced remote `agent_tasks` or local paused watchers).
- **Single-command sandbox hygiene:** Keep workspace reads and local `git` sandboxed; keep any host/network CLI call single-command without shell chaining (`&&`, `;`, `||`, `$(...)`).
