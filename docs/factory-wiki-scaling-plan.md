# Factory Wiki Scaling Refactor Plan (`linroot-wiki-code` + `wiki_hub.py`)

**Date:** 2026-12-27  
**Scope:** `dotfiles` (`factory/.config/factory/lib/wiki_hub.py`, `factory/.local/bin/factory-ctl`, agent prompts/rules, tests) and `linroot-wiki-code` (`SCHEMA.md`, `AGENTS.md`, `RW/index.md`, `RW/sources-index.md`, `RW/log.md`, `RW/logs/`)

---

## 1. Problem Statement & Verified Baseline (`2026-12-27`)

After 7 weeks of Workday Agent Factory auto-ingestion (~50 closeouts/day in December), the LLM wiki has crossed the scaling threshold anticipated in `linroot-wiki-code/SCHEMA.md` ("only once the index stops scaling: a wiki search CLI..."):

| File | Current Size | Lines | Approx. Tokens | Root Issue |
| --- | --- | --- | --- | --- |
| `RW/log.md` | `993.3 KiB` | `8,472` | `~254k` | `1,655` entries (`132` in `2026-11`, `1,523` in `2026-12`); **`777` (`47%`)** are redundant `cleanup \| commit <sha>` Commit 2 entries duplicating `git log`. Slows `markdownlint-cli2` and Obsidian. |
| `RW/index.md` | `348.5 KiB` | `928` | `~89k` | `## Sources (653)` occupies lines `9–732` (~260 KiB) with 250–1,350-char bullets, pushing `## Topics (145)` to line `733` — far past the `46 KiB` agent `read_file` truncation limit. Late-Dec `Topics` bullets also grew to `500–2,100` chars per line. |
| `RW/sources/` + `RW/raw-evidence/` | `4,610.6 KiB` | `1,273` files | — | Routine version/image bumps (`chore(...): bump ...`) generate full source + raw-evidence + 500-char index bullet + 2 log entries on every bump. |

**Observed operational failure mode:** Global AGY rules, `brain.md`, `codex/.codex/AGENTS.md`, and `pi/.pi/agent/AGENTS.md` instruct agents to read `RW/index.md` before every non-trivial task, yet a standard `46 KiB` read only sees the oldest ~13% of `Sources` (Nov–early Dec) and completely misses `## Topics` and the most recent 500+ ingests. `thinker_watch.py` (`_stage2_prompt`, L1767–1768) already had to explicitly forbid reading `RW/index.md` end-to-end.

---

## 2. Target Architecture & Invariants

### 2.1 Compact `RW/index.md` + Separate `RW/sources-index.md`

- **`RW/index.md` target budget: `<= 30 KiB`** (always fits in a single `46 KiB` agent read without truncation).
- Section order in `RW/index.md`:
  1. `# Wiki index` + intro line referencing `[[SCHEMA]]` and `[[sources-index]]`
  2. `**Status: <N> sources ingested.**` (retained and validated against on-disk `RW/sources/*.md` count)
  3. `## Topics (<N>)`
  4. `## Entities (<N>)`
  5. `## Synthesis (<N>)`
  6. `## Housekeeping`
- **`RW/sources-index.md`:** Holds `# Source index` + `## Sources (<N>)` with one concise bullet per source page (`- [[slug]] — <summary>`).
  - Because `RW/sources-index.md` is a 2-segment path under `RW/`, `verify_wiki_worktree` naturally exempts it from 3-segment knowledge-page frontmatter requirements while still enforcing wikilink validity and scoped `markdownlint-cli2`.
- **Concise summary cap (`<= 180` chars):** All newly written or updated bullets in `RW/index.md` and `RW/sources-index.md` are normalized to a single line `<= 180` characters (truncated cleanly at a word boundary with `...` if longer in `wiki_hub.py`).
- **Backward-compatible dual-mode detection in `wiki_hub.py`:**
  - If `RW/sources-index.md` exists in the worktree, `_update_index_md` routes `cat == "sources"` entries exclusively to `RW/sources-index.md` and **never** re-appends `## Sources (<N>)` to `RW/index.md`, while still updating `**Status: <N> sources ingested.**` in `RW/index.md`.
  - If `RW/sources-index.md` does **not** exist yet (legacy vaults before Phase 2 migration), `_update_index_md` preserves legacy in-place updates in `RW/index.md`.
  - `verify_wiki_worktree` validates `## Sources (<N>)` inside `RW/sources-index.md` when present, or inside `RW/index.md` when legacy.

### 2.2 Monthly `RW/log.md` Rotation + Single-Commit Ingest

- **Drop Commit 2 (`cleanup | commit <sha>`):**
  - `_run_commit_cycle_in_worktree` (currently L1656–1713 in `wiki_hub.py`) commits **once** (`docs: ingest <title>` or `docs: bump <title>`) with the existing `Factory-Wiki-Receipt: <receipt_id>` git trailer.
  - `_find_existing_receipt_commit` (L1716–1744) already inspects Commit 1's `Factory-Wiki-Receipt:` trailer, so push-timeout idempotency is 100% preserved.
  - Git history (`git log --stat`) is already canonical for commit SHAs, branches, and touched files. Removing Commit 2 cuts wiki commit volume and `RW/log.md` growth by ~50%.
- **Monthly archive rotation (`RW/logs/YYYY-MM.md`):**
  - `RW/log.md` holds the header, an `## Archives` link list pointing to `RW/logs/YYYY-MM.md`, and entries for the active month (keeping `grep '^## \[' RW/log.md | tail -5` working identically).
  - Completed prior calendar months (`YYYY-MM < current_month`) are archived **verbatim** (zero rewrites, zero history loss) into `RW/logs/YYYY-MM.md` (`parts[1] == "logs"`, automatically exempt from knowledge-page frontmatter checks in `verify_wiki_worktree`).
  - Provide `factory-ctl wiki rotate-log [--before YYYY-MM] [--dry-run] [--json]` and automatic month-rollover rotation inside `wiki_hub.py` when applying the first delta of a new calendar month (e.g., on `2027-01-01`, `2026-12` rotates automatically into `RW/logs/2026-12.md`).

### 2.3 Local Wiki Search CLI (`factory-ctl wiki search`)

- Add read-only stdlib-only command:
  ```bash
  factory-ctl wiki search <query> [--category all|topics|sources|entities|synthesis] [--tag <tag>] [--limit 15] [--json]
  ```
- Searches `resolve_wiki_dir() / "RW"` across `topics/`, `entities/`, `synthesis/`, and `sources/` (excluding `raw-evidence/` unless `--include-raw` is passed).
- Parses YAML frontmatter (`title`, `tags`, `updated`, `status`) + headings + body text; scores slug/title/tag matches above body matches; prints ranked compact results (`path`, `category`, `updated`, `title`, matched snippet) or structured JSON (`--json`).
- Works identically on `bay-claw` (Master HQ) and workstation clones (`archlinux`, `asus-nix`) without reading `RW/index.md` or `RW/sources-index.md` end-to-end.

### 2.4 Lightweight Topic-Only Ingest Mode for Routine Bumps

- `validate_wiki_delta` already supports omitting both `raw_evidence` and `source_page` when `topic_updates` is non-empty (`wiki_hub.py` L506–601).
- Add optional `"kind": "ingest" | "bump" | "review-fix"` (default `"ingest"`) to `.factory/wiki_delta.json` (`schema_version: 1`, backward-compatible):
  - When `"kind": "bump"`, `wiki_hub.py` uses log verb `bump` (`## [YYYY-MM-DD HH:MM] bump | <title>`) and commit subject `docs: bump <title>`, and allows topic-only deltas (`topic_updates` without `source_page`/`raw_evidence`).
- Policy update in `brain.md`, `AGENTS.md`, `agy/.gemini/config/plugins/workflow/rules/AGENTS.md`, and `docs/factory-wiki-workflow.md`:
  - Routine container image, Helm chart, or telemetry bumps (`chore(...): bump ...`) SHOULD use topic-only `"kind": "bump"` deltas updating the relevant `RW/topics/*.md` page (no new `RW/sources/` or `RW/raw-evidence/` files unless an incident, breaking change, or architectural finding occurred).

---

## 3. Zero-Breakage Rollout Order

**Critical ordering constraint:** `bay-claw` runs the live `wiki_hub.py` writer queue continuously. Migrating `linroot-wiki-code` **before** Phase 1 is deployed to `bay-claw` would cause the old `_update_index_md` (L1338–1342) to re-append `## Sources (N)` to `RW/index.md` and keep writing Commit 2 `cleanup | commit` entries.

```text
Phase 1A (dotfiles: wiki_hub.py dual-mode writer, single-commit, rotate-log, kind=bump)
Phase 1B (dotfiles: factory-ctl wiki search CLI + agent prompts/rules/docs)
    │
    ▼  (both merged & pushed to dotfiles origin/main)
Phase 1C (dotfiles: fleet sync-dotfiles to archlinux + bay-claw, live verification)
    │
    ▼  (bay-claw confirmed running updated wiki_hub.py)
Phase 2  (linroot-wiki-code: SCHEMA.md + AGENTS.md + one-time vault migration)
```

### Phase 1A — `dotfiles`: `wiki_hub.py` Scaling & Rotation (Backward-Compatible)

- **Target files:**
  - `factory/.config/factory/lib/wiki_hub.py`
  - `factory/.local/bin/factory-ctl` (wire `wiki rotate-log`)
  - `tests/test_factory_wiki_hub.py`
  - `docs/factory-wiki-workflow.md`
- **Deliverables:**
  1. Dual-mode `RW/sources-index.md` routing in `_update_index_md` and `verify_wiki_worktree` (preserving `**Status: N sources ingested.**` on `RW/index.md` and legacy compatibility when `RW/sources-index.md` does not yet exist).
  2. Enforce `<= 180`-char summary normalization on newly written/updated index bullets (`_truncate_index_summary`).
  3. Remove Commit 2 (`cleanup | commit <sha>`) from `_run_commit_cycle_in_worktree` while retaining `Factory-Wiki-Receipt: <receipt_id>` on Commit 1 and `_find_existing_receipt_commit` idempotency.
  4. Add `rotate_wiki_log()` (`RW/logs/YYYY-MM.md` verbatim archival for months `< before_month`, `## Archives` header link maintenance in `RW/log.md`, scoped `markdownlint-cli2` validation), expose `factory-ctl wiki rotate-log`, and auto-rotate completed prior months during `_apply_delta_to_worktree_with_stats` when a new month begins.
  5. Add optional `"kind": "ingest" | "bump" | "review-fix"` in `validate_wiki_delta` / `_apply_delta_to_worktree_with_stats` / `_run_commit_cycle_in_worktree`.
  6. Update existing tests in `tests/test_factory_wiki_hub.py` (dropping the old `"cleanup | commit "` assertion) and add new regression tests for:
     - `RW/sources-index.md` split routing (confirming `## Sources` is NOT re-appended to `RW/index.md`)
     - Legacy vault fallback (no `RW/sources-index.md`)
     - `<= 180`-char bullet truncation
     - Single-commit cycle + push-timeout receipt trailer idempotency
     - Monthly log rotation (verbatim line preservation, idempotency, archive links)
     - Topic-only `"kind": "bump"` delta

### Phase 1B — `dotfiles`: `factory-ctl wiki search` CLI & Agent Prompts/Rules

- **Target files:**
  - `factory/.config/factory/lib/wiki_hub.py` (or sibling `wiki_search.py`) + `factory/.local/bin/factory-ctl` (`wiki search`)
  - `factory/.config/factory/prompts/brain.md`
  - `factory/.config/factory/prompts/proactive.md`
  - `factory/.config/factory/permissions.json` (ensure `factory-ctl wiki search` is allowed for read-only/HQ/brain roles if needed)
  - `agy/.gemini/config/plugins/workflow/rules/AGENTS.md`
  - `AGENTS.md`, `codex/.codex/AGENTS.md`, `pi/.pi/agent/AGENTS.md`
  - `docs/factory-wiki-workflow.md`
  - `tests/test_factory_wiki_hub.py` (and `tests/test_agy_workflow_plugin.py` if assertions touch prompt text)
- **Deliverables:**
  1. `factory-ctl wiki search <query> [--category ...] [--tag ...] [--limit 15] [--json]` with deterministic ranking, frontmatter parsing, and unit tests.
  2. Update prompts/rules to:
     - Read compact `RW/index.md` (Topics/Entities/Synthesis) and use `factory-ctl wiki search <query>` for targeted lookups across `Sources` and full page bodies instead of reading `RW/sources-index.md` end-to-end.
     - Remove `"Commit 1+2"` / `cleanup | commit` references.
     - Document topic-only `"kind": "bump"` deltas for routine image/chart version bumps.

### Phase 1C — `dotfiles`: Fleet Rollout & Live Pre-Migration Gate

- **Depends on:** Phase 1A + Phase 1B merged to `dotfiles` `origin/main`.
- **Deliverables:**
  1. Run `factory-ctl fleet sync-dotfiles` to pull and restow `factory`, `agy`, `codex`, `pi` on `archlinux` and `bay-claw` (report `asus-nix` if offline).
  2. Verify `factory-ctl wiki status --json` and `factory-ctl wiki search ci-event-bridge --json` on both `archlinux` and `bay-claw`.
  3. Drain any pending queue items on `bay-claw` (`factory-ctl --on bay-claw wiki drain`), verifying single-commit ingest succeeds cleanly.
  4. Unblock the Phase 2 migration bead in `linroot-wiki-code` (`bd -C /home/linroot/vault/linroot-wiki-code update <id> --status open` + `bd dolt push`).

### Phase 2 — `linroot-wiki-code`: Schema Update & One-Time Vault Migration

- **Depends on:** Phase 1C verified live on `bay-claw` (bead created with `status: blocked` until Phase 1C completes).
- **Target files:**
  - `SCHEMA.md`, `AGENTS.md`
  - `RW/index.md`, `RW/sources-index.md`
  - `RW/log.md`, `RW/logs/2026-11.md` (and `RW/logs/2026-12.md` if run on/after `2027-01-01`)
- **Deliverables:**
  1. Update `SCHEMA.md` and `AGENTS.md`:
     - Document `RW/index.md` (`Topics`, `Entities`, `Synthesis` + `Status` count + link to `[[sources-index]]`) and `RW/sources-index.md` (`Sources`).
     - Document `<= 180`-char one-line index summary rule.
     - Document monthly `RW/logs/YYYY-MM.md` archival + active `RW/log.md`.
     - Remove the mandatory second `cleanup | commit <sha>` commit rule (noting git history + `Factory-Wiki-Receipt` trailer replace it).
     - Document lightweight topic-only `bump` ingests for routine version/chart bumps.
  2. Migrate `RW/index.md` -> `RW/index.md` + `RW/sources-index.md`:
     - Move `## Sources (653)` cleanly to `RW/sources-index.md`.
     - Reorder `RW/index.md` as `Topics` -> `Entities` -> `Synthesis` -> `Housekeeping`.
     - Compact verbose `Topics` index bullets to concise `<= 180`-char summaries so `RW/index.md` lands at **`<= 30 KiB`** (preserving all `[[slug]]` targets and exact on-disk counts).
  3. Rotate completed prior month(s) out of `RW/log.md` via `factory-ctl wiki rotate-log` (preserving every archived line verbatim in `RW/logs/2026-11.md`, plus `RW/logs/2026-12.md` on/after `2027-01-01`).
  4. Validate:
     - `markdownlint-cli2` exits `0` on all modified/created `.md` files.
     - Zero broken `[[wikilinks]]` and exact disk-count parity across `sources`, `topics`, `entities`, `synthesis`.
     - `factory-ctl wiki status --json` and `factory-ctl wiki search` pass on the migrated vault.
     - Commit, push `origin main`, and verify exact remote SHA with `git ls-remote origin refs/heads/main`.

---

## 4. Verification Matrix & Rollback

| Phase | Required Verification |
| --- | --- |
| Phase 1A | `pytest tests/test_factory_wiki_hub.py tests/test_factory.py` + `python3 validate.py` |
| Phase 1B | `pytest tests/test_factory_wiki_hub.py tests/test_factory.py tests/test_agy_workflow_plugin.py` + `python3 validate.py` |
| Phase 1C | `factory-ctl fleet sync-dotfiles` + live `factory-ctl wiki status --json` & `factory-ctl wiki search` on `archlinux` and `bay-claw` |
| Phase 2 | `markdownlint-cli2` (exit `0`), `RW/index.md` size `<= 30 KiB`, exact disk-count & wikilink verification, live single-commit delta smoke test, `git ls-remote` SHA verification |

**Rollback:** Every step is non-destructive (all 653 source pages, 620 raw-evidence artifacts, and 1,655 historical log entries are preserved verbatim). Rolling back Phase 2 is a single `git revert` on `linroot-wiki-code`; rolling back Phase 1 is a single `git revert` + `factory-ctl fleet sync-dotfiles`.
