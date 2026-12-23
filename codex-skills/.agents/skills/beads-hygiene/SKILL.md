---
name: beads-hygiene
description: Use when auditing, cleaning up, deduplicating, refactoring, or reconciling stale, orphaned, or duplicate Beads (bd) issues in a repository or across fleet repos (including [cve-lever] triage and Factory lane cross-checks). Read-only by default; mutates only after explicit user authorization.
---

# Repository Beads Hygiene & Reconciliation (`beads-hygiene`)

Run an evidence-backed audit of open, `in_progress`, `blocked`, and `deferred` Beads (`bd`) issues against live git history, repo files, active Workday Agent Factory lanes, and (for cluster/security repos) live cluster telemetry. Mutate or refactor issues only after explicit user authorization.

Use `references/audit-rubric.md` for parallel subagent briefs, classification criteria, and embedded-Dolt write commands. Use `references/kube-watch-cve-levers.md` when auditing `[cve-lever]` or `kube-watch` beads in `kube-lvl47`.

## Safety & Scope Rules

- **Read-only by default:** Never run `bd close`, `bd update`, `bd reclaim`, or `bd dolt push` during an audit unless the user explicitly authorized cleanup, closing, or refactoring.
- **Never touch active Factory work:** Always check `factory-ctl status --json` and `git -C <repo> worktree list` first. Never close, reclaim, or unclaim a bead attached to a non-terminal Factory lane (`RUN`, `HELD`, or `DONE` awaiting deploy/approval).
- **Never trust default pagination:** Always pass `--limit 0` to `bd list` (the default `--limit 50` silently hides older stale beads).
- **Unique session actor:** Pass `--actor <tool>:<session-id>` on every `bd` write invocation.
- **Serialize embedded-Dolt writes:** Do not run concurrent `bd` write commands against the same `.beads/embeddeddolt` store (avoids lock contention). Batch closures into one `bd close` call with positional `--reason` flags, and run `bd update` calls sequentially.
- **Verify live truth:** Cross-check Honcho/Wiki memory and bead notes against `git log --all`, current files, and live cluster/service state before declaring a bead stale.

## Phase 1 — Sync & Ground-Truth Collection (Read-Only)

1. **Pull latest tracker state & verify store:**
   - `bd -C <repo> where --json`
   - `bd -C <repo> dolt pull` (so local audits do not judge against an out-of-date replica)
2. **Inventory all non-closed beads (no truncation):**
   - Single repo: `bd -C <repo> list --limit 0 --json`
   - Cross-repo view: `factory-ctl beads-watch --once --plain`
3. **Check live execution state:**
   - `factory-ctl status --json` — separate genuinely active Factory lanes (`RUN`, `HELD`, `DONE`/deploying) from orphaned `in_progress` beads whose lanes were `CANCELLED` or predate Factory.
   - `git -C <repo> worktree list` and `git -C <repo> log -n 40 --oneline` — verify whether claimed worktrees still exist and whether work already landed on the default branch.
4. **Parallel codebase audit (for repos with >10 open beads):**
   - Fan out 2–4 read-only `research` subagents (`Gemini Helium (Medium)`) grouped by topic or date window using the prompt template in `references/audit-rubric.md`.
   - For each bead, verify: merged commit SHAs on default branch, live file presence, parent/child epic completion, and whether the remaining work actually belongs in a different repository (e.g., Kubernetes manifests in `kube-lvl47` vs host config in `ansible`).
5. **Domain-specific live checks (when applicable):**
   - For `kube-lvl47` `[cve-lever]` / `kube-watch` beads, follow `references/kube-watch-cve-levers.md` using `kube-lvl47/scripts/cve-triage.py` (`aggregate`, `overview`, `detail`, `waivers`) and `factory-ctl kube-watch status`.

## Phase 2 — Read-Only Report Structure

Present every non-closed bead accounted for (zero omissions, exact counts) in three clear categories:

1. **Clearly Stale / Resolved / Duplicate / Superseded (safe to close):** Cite exact live evidence (0 live CVE hits, merged commit SHA / PR, exact fingerprint duplicate, superseded fix version, or completed epic).
2. **Orphaned `in_progress`, Partial, or Wrong-Repo (close, unclaim, defer, or refactor):** Call out every `in_progress` bead that lacks an active Factory lane or worktree, half-done beads whose live incident resolved without git codification, and cross-repo misfiled beads.
3. **Active in Factory & Valid Open Backlog (keep open):** Separately list beads actively running/held/deploying in Factory right now, fresh actionable work (noting any unmerged feature branches), and valid long-term epics/backlog.

Stop and ask the user for confirmation before executing mutations unless they already requested cleanup/refactoring.

## Phase 3 — Authorized Cleanup, Refactoring & Sync

When the user authorizes mutations:

1. **Detach or reparent surviving epic children first:** Before closing a completed epic that still has optional open follow-ups, run `bd -C <repo> update <child> --parent <new-epic>` (or `--parent ""`).
2. **Reclaim expired leases cleanly before closing/unclaiming:**
   - Run `bd -C <repo> reclaim --any-replica --id <id1> --id <id2> ... --actor <actor>` for verified dead-lane `in_progress` beads (never include an active Factory lane).
   - Use `--force` *only* on pre-lease legacy `in_progress` claims verified dead (zero active lane, zero worktree) and explicitly authorized by the user.
3. **Close resolved, duplicate, and superseded beads with explicit reasons:**
   - Group into a single `bd -C <repo> close <id1> <id2> ... --actor <actor> --reason "..." --reason "..."` call (reasons map positionally per ID). Always cite the exact commit SHA, live image tag (`0C/0H`), or canonical consolidated bead ID.
4. **Refactor surviving beads for accuracy & watcher dedupe:**
   - Update drifted titles, descriptions, priorities, and labels sequentially via `bd -C <repo> update <id> ...`.
   - Use real newlines (or `--body-file`), never literal `\n` escapes.
   - Strip `auto-factory` from beads blocked exclusively on external/un-onboarded repos so proactive auto-spawn does not loop on cancelled plan lanes.
   - Preserve package names, fix versions, and CVE IDs in consolidated `[cve-lever]` titles/descriptions so `factory-ctl kube-watch` Jev Gate 11 semantic dedupe maps future scans to the canonical bead.
   - Move explicitly operator-deferred items stuck in `in_progress` to `--status deferred`.
5. **Push & verify readback:**
   - Run `bd -C <repo> dolt push`.
   - Verify final counts and statuses via `bd -C <repo> list --limit 0 --json` and confirm `git -C <repo> status --short` shows zero unintended repo edits.
