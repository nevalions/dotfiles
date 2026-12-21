# Factory Audit — Cross-Correlation Checks & Safe Improvement Rubric

Use this rubric during Phase 3 to turn raw code + telemetry outputs into accurate, zero-breakage improvement recommendations.

## 1. Mandatory Cross-Correlation Sanity Checks

Raw telemetry often misleads when read without code context. Always run these six checks:

| Check | What Looks Misleading | How to Verify & Correct |
|---|---|---|
| **Builder model retry reattribution** | Initial model shows ~100% 1st-pass while escalated tier shows 0% 1st-pass and >=1.0 avg repairs. | Check whether `VERDICT: FIX` overwrites `lanes.builder_model` in place. Compute combined true 1st-pass: `initial_completed / (initial_completed + escalated_completed)`. Cross-check `agent_tasks` completion rate by `(role, model)`. |
| **Unobserved session fallback** | High-tier `brain` model shows inflated unobserved session count. | Check whether telemetry falls back to hardcoded `MODEL_BRAIN` instead of `lane.pipeline_meta["brain_model"]`. |
| **Remote vs federated counts** | Local worker `agent_tasks` or `skills report` counts exceed Master HQ federated totals. | Check whether `fleet` snapshot serialization omits `agent_tasks` or merges per-host skill DBs. |
| **Terminal failure stage concentration** | Overall completion rate drops (~55–65%) while 1st-pass rate rises (~80–85%). | Group terminal failures by `stage` and `failure_category`. If >80% abort in `plan` (`prerequisite_parked`, `already_resolved`, `duplicate`), the bottleneck is pre-spawn admission, not builder quality. |
| **Shadow Jev gate spend** | `jev_gate` calls spike sharply in 24h while `shadow_agree_rate == 0.0`. | Compare `jev-calibration.jsonl` call counts against enabled gates in `gates.json`. Disabled gates firing in shadow mode on every watch tick burn quota without producing calibration labels. |
| **Skill Tier 3 eval gap** | All production skills report `[NOT_RUN]` despite active `skills.json` telemetry. | Check whether `factory-ctl skills eval --tier 3` hardcodes a single pilot fixture suite (`check-agents`) instead of discovering per-skill fixtures. |

## 2. Non-Breaking Classification Rubric

Rank every proposed improvement into one of three tiers. Never recommend breaking schema drops, force-pushes, or default-behavior flips without a shadow/opt-in stage.

### Tier A — Zero-Risk Surgical Fixes
Criteria:
- Restores documented parity, fixes a clear bug/typo/regex mismatch, or adds read-only/additive telemetry without altering lane state transitions or default policies.
- Independently verifiable with fast unit tests (`python3 -m unittest`) and `dotfiles/validate.py`.
- Examples:
  - Missing subcommand in `permissions.json` `--on <node>` allowlist regex.
  - Reading `pipeline_meta["brain_model"]` instead of hardcoded `MODEL_BRAIN` for unobserved rows.
  - Recording AGY `usage` tokens from headless `--output-format stream-json` runs in watchers (`thinker_watch`, `agy_watch`).
  - Reading live watcher configs rather than dataclass defaults during compatibility smoke checks.
  - Syncing duplicated `osc7577` flag sanitizers and fallback flag sets.
  - Adding an additive `initial_builder_model` field alongside mutable `builder_model`.
  - Fixing Tier 1 static warnings in tracked `SKILL.md` files and refreshing stale skill READMEs.

### Tier B — High-ROI Additive Pipeline Upgrades
Criteria:
- Meaningfully reduces token waste, lead time, human wait time, or blind spots while preserving existing lane contracts and fail-closed defaults.
- Requires targeted unit + regression tests and optional feature flag or shadow verification.
- Examples:
  - Lightweight pre-spawn admission checks in `proactive` (repo `.beads/` check, host capability tags, stale/closed-PR precheck) to avoid doomed `plan` spawns.
  - Per-state memoization/cooldown for shadow Jev gate evaluations + ground-truth backfill for `shadow_agree_rate`.
  - Pluggable per-skill `fixtures/` discovery for `factory-ctl skills eval --tier 3` (fail-closed when a requested skill has no fixture suite).
  - Syncing worker `agent_tasks` in `fleet` snapshots.
  - Extending `dotfiles/validate.py` stow checks and adding an optional `skills` Tier 1 static validation target.
  - Adding proven, narrow, low-risk read/build commands from `factory-ctl permissions candidates` to `permissions.json`.

### Tier C — Operational Hygiene & Fleet Readiness
Criteria:
- Host-level or operator maintenance outside repo code changes.
- Examples:
  - Freeing disk space on workers approaching `min_free_disk_gb`.
  - Resolving open `agy-watch` / `kube-watch` drift beads on individual nodes.
  - Auditing degraded secondary `FlashRouter` provider keys (`http_403` / circuit-breaker trips).
  - Re-running `factory-ctl fleet sync-dotfiles` when offline workers return.

## 3. Report Acceptance Checklist

Before finalizing an audit report, confirm every box:

- [ ] Both code/config state and live read-only telemetry were collected and cross-checked.
- [ ] All model numbers account for retry-upgrade reattribution and `agent_tasks` role rates.
- [ ] Every recommended improvement cites exact repo paths, quantitative evidence, risk tier (A/B/C), and verification command.
- [ ] Zero secrets, tokens, or raw private prompts appear in the output.
- [ ] Zero live factory state, databases, or active lanes were mutated during the audit.
