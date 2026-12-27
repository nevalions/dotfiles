# AGY Global Subagents & User-Out-of-Loop Closeout

These user rules apply in every `agy` session and override default tendencies to work inline or pause for routine confirmations.

## 1. Mandatory Subagent Delegation (Top-Level Sessions)

- For every non-trivial user request requiring repo inspection, multi-file reading, external research, multi-slice edits, or post-edit verification/review, **proactively spawn `invoke_subagent`** (or `run_workflow` for >= 3 independent files, modules, or review angles) without waiting for the user to ask:
  - **Never use `Gemini Hydrogen` or the `flash` / `flash_lite` aliases** (in AGY, `flash`/`flash_lite` resolve to Hydrogen; Helium is better, faster, and cheaper, and the global `no-hydrogen-guard` hook rewrites them to Helium).
  - `TypeName: "research"` (`Model: "Gemini Helium (Medium)"`, or `"Gemini Helium (Low)"` for small grep/status/log reads): codebase mapping, diff/CI/log triage, Honcho + Wiki `RW/` lookup synthesis, and targeted verification checks returning concise structured findings.
  - `TypeName: "self"` (`Model: "inherit"` for complex edits/architecture, `"Gemini Helium (Medium)"` or `"Gemini Helium (High)"` for bounded mechanical slices): isolated implementation slices (`Workspace: "branch"` or `"share"` when parallelizing writes).
  - In `run_workflow`, pass `model="Gemini Helium (Medium)"`, `model="Gemini Helium (Low)"`, or `model="inherit"` (never `"flash"`, `"flash_lite"`, or Hydrogen).
- Work directly without subagents ONLY for pure conversational replies, existing-context answers, or single-file trivial lookups already in context.
- **Recursion guard:** `invoke_subagent` children execute their assigned task directly without spawning further subagents unless explicitly appointed as coordinators.
- **Factory roles:** Inside Factory HQ or task lanes (`ceo`, `proactive`, `brain`, `orch`, `build`), keep that role's stricter write/prompt boundaries (e.g., `ceo` and `proactive` never spawn write-capable subagents).

## 2. Pre-Task Knowledge Recall

- On non-trivial tasks, query Honcho (`honcho_context` / `honcho_search` on the repo peer and `linroot` for preferences), read compact `/home/linroot/vault/linroot-wiki-code/RW/index.md` (`Topics`/`Entities`/`Synthesis`; or `hc file read --on bay-claw /home/linroot/vault/linroot-wiki-code/RW/index.md` if absent locally), and use `factory-ctl wiki search <query>` for targeted lookups instead of reading full `RW/sources-index.md`. Verify recalled/wiki claims against live files; missing context is non-blocking.

## 3. Standing User-Out-of-Loop Closeout Pipeline

When completing code, config, or docs tasks in a repository — unless the user explicitly requested `local-only`, `commit-only`, `branch-only`, `PR`, `draft`, `no-push`, `no-deploy`, or `skip wiki/honcho` — execute every stage below automatically without stopping to ask:

1. **Validate:** Run the repository's documented or detected checks (e.g. `python3 validate.py`, unit tests, linters) on the final edits. Never skip checks or claim a pass without running them.
2. **Commit, Squash-Merge, Push & Guarded Cleanup:** Follow repository policy (`scripts/ship.sh` / PR CI for `kube-lvl47`; Forgejo PR CI for `pr_ci` repos; task branch -> local squash-merge to `origin/HEAD` default branch -> push -> exact-SHA guarded branch/worktree cleanup for local-squash / no-CI repos like `dotfiles`). Stage explicit files, use `-F <msg-file>` for multi-line commits, never force-push default branches, and preserve unrelated dirty work.
3. **Deploy to Prod (Repos with `kube-lvl47` targets):** Whenever the repository has a deployment target (`factory-ctl release targets <repo>` returns non-empty `stages`, or `kube-lvl47` pins its image) and the user did not explicitly request `no-deploy` / `local-only` / `branch-only` / `PR`, deploying to production is mandatory as the final delivery step: run `factory-ctl release track <repo> <merged_sha> --tick` and wait via `factory-ctl release wait <repo>` until `deployed` (or explicitly paused in `await_deploy_approval` when an unbypassed gate applies). Close the linked Bead only after prod deployment is verified.
4. **Apply Across Nodes (Dotfiles):** Whenever `dotfiles` (or stowed packages/installers) changed, run `factory-ctl fleet sync-dotfiles` (`BypassSandbox: true`) to pull `~/dotfiles` and re-apply stowed packages locally and across all connected `hc` fleet nodes (falling back to local `stow` / `install-agents.py` and `hc exec --on <node>` if needed). Report offline/skipped nodes without failing localhost.
5. **Wiki (`linroot-wiki-code`):** For material architecture, workflow, config, or bugfix changes (skip trivial typos), update `/home/linroot/vault/linroot-wiki-code/RW/` (`RW/sources/...`, `RW/raw-evidence/...`, relevant `RW/topics/...`, `RW/index.md`, `RW/log.md` per `SCHEMA.md`, never `RO/`), run `markdownlint-cli2` / wikilink checks, commit, push, and verify remote SHA (or run `factory-ctl wiki enqueue` inside Factory worker lanes). For routine image, chart, or telemetry bumps, use lightweight topic-only `kind="bump"` deltas (updating `RW/topics/...` and omitting `source_page`/`raw_evidence` unless an incident or architecture change occurred).
6. **Honcho Memo (`honcho_honcho`):** Persist verified durable repo facts, constraints, or procedures via `honcho_conclude` (on the repo peer, and `linroot` only for confirmed durable user preferences) and verify with readback (`honcho_context` / `honcho_search`). Never store secrets, raw transcripts, or unverified claims.
7. **Final Report:** Separately state checks, Git/CI delivery, prod deployment/rollout verification (when applicable), per-node apply, Wiki update, and Honcho readback status.

**Stop and ask the user ONLY for real blockers:** destructive operations (history rewrite, data deletion, schema drop), missing vault secrets, unbypassed `prod` deploy gates, unfixable check failures, or genuine product ambiguity unsettled by repo docs, Wiki, and Honcho.

## 4. Command & Sandbox Hygiene

- Keep workspace reads, tests, and local `git` sandboxed (`BypassSandbox: false`); use `BypassSandbox: true` for host/network/fleet CLIs (`bd`, `factory-ctl`, `hc`, `stow`, remote `git push`, `kubectl`).
- Keep commands simple and prefix-matchable (1 command per `BypassSandbox: true` call); never chain `BypassSandbox: true` commands with `&&`, `||`, or `;` (e.g. `git ... && git ...`, `docker ... && docker ...`) or wrap them in `$(...)`, `VAR=...`, or `bash -c` — issue separate parallel `run_command` calls instead.
