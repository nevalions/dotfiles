---
name: factory-audit
description: Use when auditing the Workday Herdr Agent Factory pipeline, model migrations (such as Gemini Helium), newly added skills, live telemetry, Jev gate efficiency, or non-breaking improvement opportunities. Read-only by default; delegates collection to lower-model subagents.
---

# Workday Herdr Agent Factory Audit & Improvement Pipeline

Run a repeatable, strictly read-only audit of the Agent Factory pipeline, model routing, skill catalog, and federated telemetry using lower-model subagents for collection and a higher-reasoning coordinator for cross-correlation.

## Safety & Scope Rules

- **Read-only by default:** Never mutate live Factory state, SQLite ledgers, configs, beads, or running lanes during an audit. Do not run `spawn`, `tick`, `drain`, `sync`, `pause`, `resume`, `up`, `decide`, or `deliver-*`.
- **No secret exposure:** Redact or omit tokens, API keys, and raw private prompt text when reading `~/.config/factory/.env`, `state.db`, or transcripts.
- **Verify recalled memory:** Cross-check Honcho and Wiki claims against live code, git history, and `factory-ctl` outputs before citing them as current truth.
- **No unrequested code edits:** Stop after producing the evidence-backed report and prioritized non-breaking backlog unless the user explicitly authorizes implementing specific fixes or authoring a deliverable.

## Multi-Subagent Pipeline Workflow

Use `references/pipeline-template.md` for copy-ready subagent briefs and exact read-only commands, and `references/improvement-rubric.md` for cross-correlation checks and Tier A/B/C ranking.

### Phase 1 — Parallel Collection (Lower Models)

Launch four independent collection tracks in parallel so raw diffs, inventories, docs, and CLI tables stay out of the coordinator's main context:

1. **Track 1 — Pipeline, Model Routing & Gate Mapper (`research`, `Gemini Helium (Medium)`):**
   - Inspect recent `dotfiles` git commits touching `factory/`, `agy/`, and `herdr-app/`.
   - Map model constants, tier ladders, effort handling, `FlashRouter` chains, all Jev gates, watchers, and permission allowlists across `factory/.config/factory/lib/jev_questions.py`, `factory/.config/factory/lib/llm_router.py`, `factory/.config/factory/lib/controller.py`, `factory/.config/factory/permissions.json`, `factory/.config/factory/lib/agy_watch.py`, `factory/.config/factory/lib/thinker_watch.py`, `factory/.config/factory/lib/telemetry.py`, and both `osc7577` modules (`agy/.gemini/antigravity-cli/osc7577.py` and `factory/.config/factory/lib/osc7577.py`).
2. **Track 2 — Skills & Packaging Auditor (`research`, `Gemini Helium (Medium)`):**
   - Inventory all skill roots (`codex-skills/.agents/skills/`, `claude-skills/.claude/skills/`, `hermes/`, `pi/`, `kimi/`), recent skill commits, and symlink parity.
   - Check `dotfiles/validate.py`, `factory/.config/factory/lib/fleet.py` package sync lists, `factory/.config/factory/skills.json`, and Tier 1–3 eval wiring in `factory/.config/factory/lib/skills_eval.py` and `factory/.local/bin/factory-ctl`.
3. **Track 3 — Docs & Wiki Collector (`research`, `Gemini Helium (Low)`):**
   - Summarize `docs/factory-*.md`, `AGENTS.md`, `AGENT-INSTALL.md`, and `~/vault/linroot-wiki-code/RW/index.md` + recent `RW/log.md` entries (report cleanly if the wiki vault is outside sandbox access).
4. **Track 4 — Live Stats & Telemetry Collector (`self`, `Gemini Helium (Medium)`, strictly read-only):**
   - Run read-only `factory-ctl` status/stats commands (`stats --no-sync-tokens` across all-time/7d/24h, `fleet status`, `hq-snapshot`, `skills inventory` & `report`, `permissions stats` & `candidates`, `release list`, and watcher `status` commands for `proactive`, `kube-watch`, `agy-watch`, `thinker-watch`, `wiki`).
   - Run read-only SQLite aggregation queries on `~/.local/state/factory/state.db` and summarize `jev-calibration.jsonl` counts/margins.

### Phase 2 — Coordinator Memory Recall

While Track 1–4 run in parallel, the coordinator queries Honcho (`honcho_context` and `honcho_conclude` list on the `dotfiles` peer and `linroot` for durable user preferences) to surface known caveats, recent migrations, and standing conventions.

### Phase 3 — Cross-Correlation & Non-Breaking Synthesis

Combine all four subagent reports with Honcho context using the mandatory sanity checks in `references/improvement-rubric.md`:

- **Model attribution audit:** Check whether `VERDICT: FIX` tier upgrades overwrite `lanes.builder_model` (which artificially inflates the initial model's first-pass rate and deflates the escalated model's rate) and reconcile against `agent_tasks` per-role completion rates.
- **Stage failure concentration:** Measure what share of terminal failures occur in `plan` (`prerequisite_parked`, `already_resolved`, `duplicate`) vs `implement`/`deliver`.
- **Jev gate efficiency:** Compare 24h vs 7d vs all-time `jev_gate` call counts, `low_margin` / `transport_unsure` rates, disabled gates still firing in shadow mode, and `shadow_agree_rate`.
- **Skill ROI & eval coverage:** Compare top-loaded skills and pass rates against Tier 1 static findings and Tier 3 fixture availability.
- **Fleet & host health:** Check free disk vs `min_free_disk_gb`, offline nodes, open `agy-watch` / `kube-watch` warnings, and provider circuit-breaker failures.

### Phase 4 — Deliverable Format

Produce a concise, evidence-backed report (or markdown artifact for large audits) with:

1. **Executive Scorecard:** Fleet readiness, throughput/first-pass/lead-time trends, permission wait trend, release & wiki queue health.
2. **Model Performance Table:** Raw stats plus corrected attribution interpretation (e.g., combined initial + escalated 1st-pass rate and per-role `agent_tasks` rates).
3. **Failure, Jev & Skill Bottlenecks:** Concrete counts with exact file paths and line numbers.
4. **Prioritized Non-Breaking Improvement Backlog:** Grouped into **Tier A (Zero-risk surgical fixes)**, **Tier B (High-ROI additive pipeline upgrades)**, and **Tier C (Operational hygiene)** — each item citing exact files, evidence, risk level, and verification command.
5. **Follow-Up Options:** Offer clean next actions (file beads, implement Tier A batch, run targeted Tier 3 evals) without mutating anything unprompted.
