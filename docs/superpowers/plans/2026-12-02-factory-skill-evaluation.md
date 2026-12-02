# Do Factory skills earn their place?

**Date:** 2026-12-02
**Bead:** `dotfiles-mqy`
**Scope:** Workday Herdr Agent Factory (`factory/`) — **Antigravity (`agy`)** across all factory roles/models and **OpenCode Go** (`deepseek-v4.1-flash`). Pi and Pi Team are explicitly out of scope for this issue.

**First milestone:** demonstrate on one read-only skill (`check-agents`) that `factory-ctl` can observe when an `agy` session (interactive factory lane pane or headless `--print` run, plus linked subagents) loads the skill, whether the task passed independent verification, and what the run cost in latency and tokens across factory models. Compare matched with-skill vs without-skill pairs. Deliver read-only `factory-ctl skills` CLI (`report --json`, table, `tui`) and a read-only `Skills` tab (`6`) in `factory-ctl beads-watch` HQ TUI backed by the same queries and `~/.local/state/factory/state.db`. This is a TODO plan, not a claim that collection or evaluation is running.

---

## Factory Runtime & Model Matrix

- **Antigravity (`agy`) lane & audit models** (defined in `factory/.config/factory/lib/jev_questions.py` and `artifacts.py`):
  - `ceo` / `brain` / cold adversarial review: `gemini-4-neon-high` (`effort: high`)
  - `orch` / cold cleanup audit: `gemini-4-hydrogen-high` (`effort: high`)
  - `build` (default): `gemini-4-hydrogen-medium` (`effort: medium`)
  - `build` (mechanical fast lane): `gemini-4-hydrogen-low` (`effort: low`), escalatable to `gemini-4-hydrogen-high`
  - AGY `invoke_subagent` tiers (`research` / `self`): `flash_lite`, `flash`, `inherit`, `pro`
- **OpenCode Go (`opencode_go`)** (reused via `OpenCodeGoClient` in `factory/.config/factory/lib/advisor.py`):
  - `opencode-go/deepseek-v4.1-flash` (`https://opencode.ai/zen/go/v1`, mandatory `x-opencode-session` header, key from `OPENCODE_GO_API_KEY` or `0600` `.env`)

---

## 1. Define what we can observe (AGY-native)

- [ ] **Inventory the skills AGY actually resolves** in a disposable checkout/profile following Antigravity's discovery precedence:
  1. Workspace hierarchical `.agents/skills/*/SKILL.md` (and `.agent/`, `_agents/`, `_agent/`, `.agents/skills.json`) walking from CWD to repo root.
  2. Global `~/.agents/skills/*/SKILL.md` (stowed from `codex-skills/.agents/skills/`), `~/.gemini/config/` (global skills/plugins), and built-in skills (`~/.gemini/antigravity-cli/builtin/skills/*/SKILL.md`).
  Record name, source tier (`workspace`, `global`, `plugin`, `builtin`), canonical realpath (resolving GNU Stow symlinks to one identity), content digest (including referenced scripts, docs, and fixtures in evaluation revisions), and invocation eligibility (automatic progressive disclosure vs explicit invocation). Surface same-name collisions and precedence overrides rather than combining different skills.
- [ ] **Test installed vs visible** before blaming a model for a missed load. In a fresh isolated `HOME`/workspace, plant synthetic skill descriptions with a unique trigger near the start or end; repeat with a crowded catalog. Compare what AGY actually advertises via progressive disclosure against the fixture in memory. Record only counts of full, partial, and missing descriptions plus catalog size; if the prompt boundary cannot be observed directly, report `unknown`. Do not assume AGY uses another harness's truncation limit.
- [ ] **Distinguish four states:**
  - **advertised:** present in the resolved skill catalog for the session's workspace/profile.
  - **requested:** explicit prompt/operator instruction or slash command naming the skill.
  - **loaded:** confirmed `read_file` tool call targeting the resolved `SKILL.md` in `PLANNER_RESPONSE.tool_calls` paired with a successful `GENERIC` tool result (not a denied, truncated-error, or missing read).
  - **task_verified:** an independent check or lane verification passed.
  A failed/denied read is not a load. A read is not proof the instructions were followed. Count repeated reads within a session separately from distinct lanes/tasks using a skill.
- [ ] **Probe all AGY observation routes** with synthetic inputs: direct `read_file` on `SKILL.md`, shell reads via `run_command`, headless `agy --print --output-format stream-json`, and `invoke_subagent` child transcripts under `~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`. Document which signals the installed `agy` version reliably exposes. For any route with no reliable signal (e.g., `--remote-agent`, missing Herdr session linkage, unlinked child conversations), report `unobserved`, never `0`. Do not infer skill use from prose handoffs.

---

## 2. Collect the minimum into `factory-ctl` (`state.db`) and build CLI + HQ TUI

- [ ] **Extend `telemetry.py` and `ledger.py` for opt-in skill telemetry:**
  - Reuse `discover_agy_sessions_for_lane` (`factory/.config/factory/lib/telemetry.py`) and stream `transcript.jsonl` to extract skill-load observations alongside existing `PLANNER_RESPONSE` token accounting.
  - Support tracing AGY `invoke_subagent` children only when the child conversation ID is verifiably linked from parent tool results; mark unlinked subagents or opaque routes `unobserved`.
  - Persist **allowlisted metadata only** in private `~/.local/state/factory/state.db` (outside Git): random/hashed task/run/attempt IDs, `lane_id` (or `eval_run_id`), `runtime` (`agy` | `opencode_go`), `role` (`ceo` | `orch` | `brain` | `build` | `subagent` | `cold_audit` | `eval`), `model`, `effort`, `skill_id`, `skill_revision`, `evidence_kind`, `outcome` (`pass`, `fail`, `unknown`), elapsed time, tool call count, and normalized token counters (`input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `reasoning_tokens`). Link retries/repair rounds to the original lane/task.
  - Persist **no** commands, raw filesystem paths, prompts, thinking text, tool outputs, or credentials.
  - Default **off** for passive live collection (explicit opt-in via config/env/flag); support explicit deletion/purge and 30-day retention expiry. A full, locked, or unavailable DB must never block a factory lane.
- [ ] **Ship `factory-ctl skills` CLI (`report` + `--json`):**
  - Filterable by `--since`, `--skill`, `--revision`, `--runtime`, `--model`, `--role`, and `--source` (`live` vs `eval`/`fixture`).
  - Show observed loads, repeated reads, distinct lanes/tasks, retries, verified passes / evaluated tasks, unknown outcomes, and measurement coverage (`observed` vs `unobserved`).
  - Efficiency summary: median elapsed time, tool calls, and normalized input/cache/output/reasoning tokens; mark missing counters `unavailable`.
  - **Multi-skill invariant:** tasks loading multiple skills may appear in each skill's row, but CLI/TUI reports must NEVER sum per-skill rows as independent work or double-charge a lane's total tokens across multiple skills.

### Terminal Dashboard (`factory-ctl beads-watch` HQ TUI + `factory-ctl skills tui`)

- [ ] **Integrate a read-only `Skills` tab (key `6`) into `factory-ctl beads-watch`** (`factory/.config/factory/lib/hq_tui.py`, alongside `0:Dash / 1:Beads / 2:Stats / 3:Lanes / 4:Graphs / 5:Releases`), and expose standalone **`factory-ctl skills tui`** sharing the exact same pure layout renderer and queries as `factory-ctl skills report --json`.
- [ ] **Strict read-only invariant:** opening or refreshing `Skills` tab, `factory-ctl skills tui`, or `factory-ctl skills report --json` must NEVER start a collector, model call, or evaluation. Works in `herdr` TUI, `herdr-app` + `hc`, or an ordinary shell with no web server or Herdr dependency.
- [ ] **Layout & drill-down:** start on a sortable skill list; open/expand a skill revision to inspect usage by runtime/role/model, Tier 1 static findings, Tier 2 overlap candidates, and Tier 3 paired with/without-skill pass deltas, latency, and tokens. Show model, effort, sample size, and last evaluation timestamp; visually distinguish **not_run**, **blocked**, and **unknown** from a measured `0`.
- [ ] **TUI verification:** test in a narrow terminal with fixture data — select a skill, expand/collapse, filter, resize, refresh, and quit without corrupting the shell. Assert rendered totals match `factory-ctl skills report --json`. Manually verify inside a Herdr pane before marking Herdr support complete.

---

## 3. Test routing, correctness, and value separately (Hybrid Evaluation Policy)

**Evaluation model policy (Hybrid):**
- **Tier 2 (overlap) & fast Tier 3 screening:** pin OpenCode Go `opencode-go/deepseek-v4.1-flash` via the existing `OpenCodeGoClient` (`factory/.config/factory/lib/advisor.py`) and record usage with `record_opencode_usage`.
- **Tier 3 (authoritative factory value trials):** run matched with/without-skill pairs directly on the factory's actual `agy` models (`gemini-4-hydrogen-low`, `gemini-4-hydrogen-medium`, `gemini-4-hydrogen-high`, `gemini-4-neon-high`, with explicit `--model`, `--effort`, `--print`, and isolated `--settings`), so skill value is verified on the exact models executing factory lanes.
- Pin and record `runtime`, `model`, and `effort` separately for every evaluation run. This is an evaluator setting, not a mutation of factory lane defaults.

- [ ] **Adapter & strict no-fallback policy:** verify both the OpenCode Go adapter (`deepseek-v4.1-flash`) and the AGY headless evaluator adapter (`agy --print` with isolated `--settings` / `--disable-slash-commands` or clean profile). Record the resolved provider/runtime/model/effort per run. If credentials, `agy` binary, quota, or adapter support are missing, mark the tier **blocked** with a concrete reason; NEVER silently switch providers or models. Test with fakes before any opt-in live smoke test. Use only approved synthetic or public fixture content for remote calls.
- [ ] **Tier 1 — Static preflight (offline):** check frontmatter (`name`, `description`), relative references, required helpers, and AGY progressive-disclosure readiness from a clean temporary home. Include a missing helper and a machine-specific absolute path as failing fixtures. Trial NVIDIA `SkillEvaluator` offline Tier 1 on synthetic skills only; verify AGY/dotfiles compatibility separately. Review findings before any edit: a scanner flag is not grounds to remove a safeguard.
- [ ] **Tier 2 — Semantic overlap:** use OpenCode Go `deepseek-v4.1-flash` to assess candidate pairs against labeled overlapping and distinct skills. Show pair, verdict, method, model, and skill revisions in CLI/TUI. `SkillEvaluator`'s native Tier 2 also uses embeddings: verify a supported local embedding step for candidate retrieval; do not send embeddings to an undeclared provider or assume Flash exposes an embeddings endpoint. Explicitly label Flash-only pairwise comparison as a separate method if native Tier 2 cannot run. Require a near-miss routing test before recommending consolidation.
- [ ] **Tier 3 — Paired runs (`factory-ctl skills eval`):** require an explicit run command, explicit `--runtime`/`--model`/`--effort` target(s) (supporting both `opencode-go/deepseek-v4.1-flash` screening and factory `agy` models), and hard call/token/time budgets; exhausted budgets yield `incomplete` pairs, never failures of the skill. Prefer deterministic fixture assertions; display any generative rubric judgment separately, never as independent ground truth.
- [ ] **Pilot skill — `check-agents` (`codex-skills/.agents/skills/check-agents/SKILL.md`):**
  - Create disposable instruction files with distinct global/project canaries, a no-canary case, and an unrelated task.
  - **Routing test:** for automatic progressive disclosure, count `expected_loads`, `missed_loads`, and `unexpected_loads`. Test explicit invocation separately so forced loads cannot inflate automatic-selection scores.
  - **Behavior test:** grade deterministically against the fixture, not the model's self-rating. Require both planted markers and exact scopes in the positive case, and explicit absence with zero invented markers in the negative case. Assert no fixture files changed. Keep default tests (`tests/test_factory.py`) 100% offline using fabricated AGY `transcript.jsonl` streams, mocked OpenCode Go payloads, and known good/bad answers.
  - **Value test:** in an explicitly enabled live pilot, run matched pairs with the skill available vs absent in fresh isolated profiles/workspaces. Keep runtime, model, effort, task, tools, limits, and fixture revision fixed; alternate order and repeat. Never remove mandatory safeguards from real sessions. Report pass-rate difference in percentage points, paired differences in elapsed time and tokens per `(runtime, model, effort)`, sample size, and disagreement across repetitions. Lower cost with worse correctness is a trade-off, not a win. Live usage rates alone establish no causal benefit.
- [ ] **Integration gate:** replay duplicate `read_file` calls, denied/failed `SKILL.md` reads, linked and unlinked AGY subagents, retries, missing token counters, interrupted runs, and SQLite storage failures. Check exact expected report rows, zero double-counted tasks/tokens, and that a planted sensitive canary string in prompts/paths/outputs never reaches `state.db` or CLI/TUI output. Smoke-test opt-out: identical factory lane behavior, zero skill records written. Label fixture/fake runs separately from live evidence.

---

## 4. Turn findings into maintenance decisions

- [ ] Run one pilot report combining observed factory AGY runs (or controlled `agy` pilot runs) and Tier 1/2/3 evaluations across the target factory models. Show coverage gaps and inconclusive results alongside passes. Before expanding, agree on a task-specific quality floor and acceptable time/token overhead; do not pick thresholds after seeing results.
- [ ] Review after a skill revision and monthly during the pilot: **Keep** for verified benefit; **Revise description** for routing/visibility misses; **Revise instructions/scripts** for behavior failures; **Collect more evidence** for low volume or mixed results. Require human review before merging, disabling, or retiring a skill. Rare high-stakes skills get regression fixtures, not a popularity cutoff.
- [ ] Expand one skill at a time. For skills with side effects, add a fake service or temporary repository and assertions on both required and forbidden actions before any live trial. Promote a fixture to the local regression suite once it reliably catches a known bad result. (Optional follow-up: surface propose-only skill maintenance recommendations in `factory-ctl advise`.)

---

## Why these checks are here

- The [Агенты Романа video](https://www.youtube.com/watch?v=6AQKIsToaj4) reports two useful failures: at [11:43](https://www.youtube.com/watch?v=6AQKIsToaj4&t=703s), direct invocation worked while the automatic-selection trigger lay beyond the visible portion of the description; at [17:00](https://www.youtube.com/watch?v=6AQKIsToaj4&t=1020s), a scanner flagged code that *enforced* localhost-only testing; the [18:12](https://www.youtube.com/watch?v=6AQKIsToaj4&t=1092s) recheck raised the structural score from 82 to 95.2 without measuring any improvement in task performance.
- NVIDIA Developer's [Ask the Experts: Evaluating Agent Skills](https://www.youtube.com/watch?v=4rI0zATFxYI&t=893s) and [NVIDIA/SkillEvaluator](https://github.com/NVIDIA/SkillEvaluator) separate static checks (Tier 1), semantic overlap (Tier 2), and live paired with/without-skill evaluation (Tier 3). Reuse its checks where they fit; the factory pilot still needs AGY-specific visibility, transcript-load, and multi-model outcome evidence.

## Repository starting points

- `factory/.config/factory/lib/telemetry.py` — AGY `transcript.jsonl` streaming parser, `discover_agy_sessions_for_lane`, and `record_opencode_usage`
- `factory/.config/factory/lib/ledger.py` — SQLite `~/.local/state/factory/state.db` schema and upserts
- `factory/.config/factory/lib/advisor.py` — `OpenCodeGoClient` (`opencode-go/deepseek-v4.1-flash`, `x-opencode-session`, secure `.env` key loading)
- `factory/.config/factory/lib/artifacts.py` — headless `agy --print` invocation patterns (`run_adversarial_review`, `run_cleanup_audit`)
- `factory/.config/factory/lib/jev_questions.py` — factory model constants (`MODEL_CEO`, `MODEL_ORCHESTRATOR`, `MODEL_BRAIN`, `MODEL_BUILDER_DEFAULT`, `MODEL_BUILDER_FAST`)
- `factory/.config/factory/lib/hq_tui.py` & `factory/.config/factory/lib/stats.py` — HQ TUI tabs (`Dash / Beads / Stats / Lanes / Graphs / Releases`) and aggregation helpers
- `factory/.local/bin/factory-ctl` — CLI entrypoint
- `tests/test_factory.py` — offline factory unit/integration test suite
- `codex-skills/.agents/skills/check-agents/SKILL.md` — pilot read-only skill
