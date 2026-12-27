# Multi-Node Factory Wiki Hub & Serialized Writer Queue

This document describes the Workday Herdr Agent Factory wiki workflow for `linroot-wiki-code` across `bay-claw` (Master HQ), worker nodes (`archlinux`, `asus-nix`), and Obsidian.

## Topology (1A / 2A / 3A)

- **Canonical remote (1A):** Forgejo (`ssh://git@git.butakov.su:2222/nevalions/linroot-wiki-code.git`, branch `main`) remains the single source of truth.
- **Managed Master HQ Hub (`bay-claw`):** `bay-claw` maintains a managed `/home/linroot/vault/linroot-wiki-code` checkout for read-only `ceo` / `proactive` `read_file` access and runs the single serialized writer queue (`wiki_queue` in SQLite `state.db`).
- **Serialized `SCHEMA.md`-conformant writer (2A):** `linroot-wiki-code/SCHEMA.md` is unchanged. Every queued delta is applied sequentially on Master HQ inside an isolated temporary linked git worktree based on freshly fetched `origin/main`, validated against `RW/`-only, frontmatter, disk-count `RW/index.md` / `RW/sources-index.md`, wikilink, and delta-scoped `markdownlint-cli2` checks (only newly added/modified lines vs `HEAD` block the delta; pre-existing errors on untouched historical lines or verbatim-rotated archive lines surface as a single deduped `wiki_hub_lint` alert), shipped as a single commit (`docs: <kind> <title>`, defaulting to `ingest`, carrying the `Factory-Wiki-Receipt: <receipt_id>` trailer), pushed non-force with `ls-remote` SHA verification, and fast-forwarded into the local hub checkout.
  - **Dual-mode split index:** When `RW/sources-index.md` exists, `cat == "sources"` bullets route exclusively to `RW/sources-index.md` (never re-appending `## Sources` to `RW/index.md`), while `**Status: N sources ingested.**` remains updated and validated on `RW/index.md` and `## Sources (N)` is validated on `RW/sources-index.md`. Legacy vaults lacking `RW/sources-index.md` continue updating `RW/index.md` in place.
  - **Single-line `<= 180`-char index bullets:** Newly inserted or updated index bullets in `RW/index.md` and `RW/sources-index.md` collapse whitespace to a single line and truncate cleanly at a word boundary with `...` (keeping inline code and `[[wikilinks]]` balanced) without rewriting untouched historical bullets.
  - **Automatic monthly log rotation:** Before appending a new log entry, completed prior-month entries in `RW/log.md` are archived verbatim (fence-aware, partitioned per entry month) into `RW/logs/YYYY-MM.md` with sorted `## Archives` wikilink pointers in `RW/log.md`.
- **Git-native workstations & Obsidian (3A):** `archlinux`, `asus-nix`, and Obsidian use git-native pull/commit/push + Obsidian Git against `git.butakov.su` rather than Syncthing over `.git` working trees. Concurrent workstation/Obsidian pushes that cause a `non-fast-forward` rejection trigger clean re-fetch and re-apply retries (`nff_push_retries=3`, up to 4 in-call attempts) without force-pushing.
- **Persistent transient failure recovery:** Git network operations use a `60s` default timeout (`git_network_timeout_s`) with `GIT_SSH_COMMAND="ssh -o BatchMode=yes"` (when unset), and both `subprocess.TimeoutExpired` / `OSError` and git/SSH errors are classified as `error_kind="transient"` (never immediately terminal on attempt 1). Transient failures retry with exponential backoff (`30s..300s` across `max_attempts=5`) before opening a `wiki_queue_failed` alert, and continue persistent cooldown auto-retries (`failed_transient_cooldown_s=600s`, including legacy timeout-failed rows) until the remote recovers and auto-resolves the alert (`resolved_by="wiki_delta_applied"`). Non-retryable `WikiValidationError` (`error_kind="validation"`) fails closed without auto-retry until fixed with `enqueue --replace` or `drop`. If a `git push` times out after Forgejo has already accepted the commit, `ls-remote` / `Factory-Wiki-Receipt` trailer inspection prevents duplicate commits on retry, and temporary worktrees are pruned automatically (`git worktree prune`).

## Worker Closeout Delta Receipt (`.factory/wiki_delta.json`)

In default `queue` mode, worker lanes never hold `WAIT_WIKI_LOCK` and never push directly to `git.butakov.su`. At closeout, `brain-<id>` writes `.factory/wiki_delta.json`, runs `factory-ctl wiki enqueue .factory/wiki_delta.json`, and writes `.factory/closeout.json`. During rendering (and `preflight_wiki_delta_markdown`), `wiki_hub.py` safely wraps bare `http(s)://` URLs (`MD034`) and bare angle-bracket placeholders like `<siteKey>` (`MD033`) in backticks in newly written prose without modifying fenced code blocks, inline code spans, markdown links/images, reference link definitions, valid URL/email autolinks, HTML comments, `[[wikilinks]]`, YAML frontmatter scalars, or pre-existing lines in `RW/log.md`, `RW/index.md`, and existing topic pages. Both `factory-ctl wiki validate` and `factory-ctl wiki enqueue` (as well as closeout fallback enqueue) render candidate markdown in a temp directory and run `markdownlint-cli2` preflight before queueing; `validate` reports `"sanitized": true|false` in `preflight`, and non-sanitized violations (such as `@`-tokens like `postfix@-.service`/`tar@8.x`, `MD037`, `MD038`, or raw HTML tags with attributes/closing/self-closing syntax) still fail closed:

```json
{
  "schema_version": 1,
  "title": "Example feature delivery",
  "summary": "Delivered verified change X with 12/12 tests passing.",
  "raw_evidence": {
    "slug": "example-feature-2026-12-08",
    "content": "# Raw Evidence\n\n- Commit: abcdef123456\n"
  },
  "source_page": {
    "slug": "example-feature-2026-12-08",
    "tags": ["factory", "example"],
    "key_claims": ["Claim verified by unit tests."],
    "related": ["workday-herdr-agent-factory"]
  },
  "topic_updates": [
    {
      "category": "topics",
      "slug": "workday-herdr-agent-factory",
      "section": "Updates",
      "bullets": ["Added feature X (see [[example-feature-2026-12-08]])."],
      "tags": ["factory"]
    }
  ]
}
```

- Slugs must match `^[a-z0-9][a-z0-9-]{0,119}$`.
- Optional `"kind": "ingest" | "bump" | "review-fix"` (default `"ingest"`). Log entries record `## [YYYY-MM-DD HH:MM] <kind> | <title>` and commits use `docs: <kind> <title>`. Routine container image, Helm chart, or telemetry bumps should use lightweight topic-only `"kind": "bump"` deltas omitting `source_page`/`raw_evidence` unless an incident or architecture change occurred.
- Categories are restricted to `topics`, `entities`, `synthesis`.
- Paths outside `RW/` (`RO/`, `SCHEMA.md`, `AGENTS.md`, `.obsidian/`) and secret-like token patterns are rejected.
- If Master HQ is offline when a worker finishes closeout, the receipt is persisted locally as `pending_relay` in `state.db`, retried on worker ticks, and pulled idempotently by Master HQ `_poll_fleet_master()` once back online.

## Provisioning & Operations Runbook (`bay-claw`)

```bash
# 1. Stow updated factory package on bay-claw
stow -R --no-folding factory

# 2. Initialize config (~/.config/factory/wiki.json) and clone/sync hub
factory-ctl wiki init

# 3. Inspect hub checkout, markdownlint-cli2 availability, and queue
factory-ctl wiki status --json

# 3b. Search local RW/ wiki pages (pair with compact RW/index.md Topics/Entities/Synthesis instead of full RW/sources-index.md)
factory-ctl wiki search <query> [--category all|topics|sources|entities|synthesis] [--tag <tag>] [--limit 15] [--include-raw] [--json]

# 4. Manual hub refresh, queue inspection, tick, drain, retry, replace, drop, or log rotation
factory-ctl wiki sync
factory-ctl wiki queue
factory-ctl wiki tick
factory-ctl wiki drain
factory-ctl wiki retry <receipt_id>
factory-ctl wiki enqueue <path> --replace
factory-ctl wiki drop <receipt_id>
factory-ctl wiki rotate-log [--before YYYY-MM] [--dry-run] [--json]
```

- `factory-ctl wiki enqueue --replace` overwrites an existing `failed`, `pending`, or `pending_relay` receipt (preserving `created_at`, resetting `attempts=0` and `last_error=''`, and forwarding `--replace` on worker relay). It rejects `applied`, `processing`, and `relayed` receipts without mutation and keeps any open `wiki_queue_failed` alert open until applied or dropped.
- `factory-ctl wiki drop <receipt_id>` removes a non-`applied`, non-`processing` receipt from `wiki_queue`, records a `wiki_delta_dropped` event, and resolves matching open `wiki_queue_failed` alerts (`dedupe_key=wiki_queue:<receipt_id>`, or unkeyed legacy title fallback when no other failed item shares the title) with `resolved_by="wiki_delta_dropped"`.

## Legacy Direct Mode Fallback

To opt back into per-lane `WAIT_WIKI_LOCK` + direct `deliver-push` writes, set `"mode": "direct"` in `~/.config/factory/wiki.json` or export `FACTORY_WIKI_MODE=direct`.
