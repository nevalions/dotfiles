# Beads Hygiene — Audit Rubric & Subagent Templates

Use this reference alongside `SKILL.md` when auditing a repository's Beads (`bd`) backlog and executing authorized cleanup.

## Parallel Subagent Fan-Out Pattern

When a repository has more than ~10 non-closed beads, split the beads into 2–4 topical or chronological slices and spawn parallel `research` subagents (`Model: "Gemini Helium (Medium)"`; never Hydrogen or `flash`/`flash_lite`).

### Subagent Prompt Template

```text
Audit these <repo> beads against <repo_path> git history (`git log --all`) and live repository files:
1. <bead-id-1> (<short title / claim>)
2. <bead-id-2> (<short title / claim>)
...

For each bead:
- Search `git log --all` (commit messages and diffs) and live files for the bead ID, referenced scripts/roles/playbooks/manifests, and target versions.
- Check whether work exists only on an unmerged branch (`git branch -a --contains <sha>`).
- Classify as: DONE/MERGED, DONE ON UNMERGED BRANCH, PARTIAL (state exact done vs remaining), SUPERSEDED (cite replacing bead/commit), WRONG REPO (cite owning repo), or OPEN/VALID.

Return exact commit SHAs, file paths, and concise factual evidence. Read-only; do not edit files or run mutating bd commands.
```

## Classification Checklist

Verify each non-closed bead against these six stale-bead failure modes:

1. **Already landed on default branch:** A later commit or PR resolved the issue without referencing or closing the original bead (common with migrations, doc fixes, and periodic model/version watch sweeps).
2. **Orphaned `in_progress` claim:** Status is `in_progress`, `assignee` is a dead agent/user session (`codex:...`, `pi-team:...`, or `linroot` from a `CANCELLED` Factory lane), and neither `factory-ctl status --json` nor `git worktree list` shows active work.
3. **Completed epic kept open by one optional follow-up:** All core milestones landed and were verified live; only a tangential P3/P4 follow-up or physical hardware note remains as a child. Reparent/detach the child and close the epic.
4. **Wrong repository ownership:** The repo's own scope landed, while the remaining work lives in another repo (e.g., Kubernetes CronJobs/Alertmanager/SeaweedFS manifests belong in `kube-lvl47`, app quality acceptance belongs in the app repo).
5. **Exact duplicates & superseded intermediate targets:** Multiple automated watcher beads share the same fingerprint or target older intermediate versions when a newer bead already covers the higher target version.
6. **Live incident fixed, git codification dropped:** A P1 incident was resolved live weeks ago, no regression occurred, and its old worktree was deleted without merging scripts/docs. Do not silently lose the drift reminder — either close with live evidence or unclaim and re-scope to P3/P4 codification.

## Safe Embedded-Dolt Mutation Patterns

Embedded Dolt (`.beads/embeddeddolt`) uses a single-writer lock. Run write commands sequentially (one at a time per repo), never in parallel against the same repo.

### 1. Reclaim expired leases (preferred over `--force`)

```bash
bd -C <repo> reclaim --any-replica --id <id1> --id <id2> --actor <actor>
```

Only pass `--force` on `bd close` or `bd update` when a legacy pre-lease `in_progress` claim has **zero** active Factory lane, **zero** active worktree, and explicit user authorization.

### 2. Batch close with positional reasons

`bd close` maps repeated `--reason` flags positionally to the listed IDs:

```bash
bd -C <repo> close <id1> <id2> --actor <actor> \
  --reason "Done: merged in <sha> and verified live." \
  --reason "Superseded by <canonical-id>."
```

### 3. Reparent / detach child before closing parent epic

```bash
bd -C <repo> update <child-id> --parent <new-epic-id> --actor <actor> \
  --append-notes "Reparented from completed epic <old-epic-id>."

bd -C <repo> update <child-id> --parent "" --status open --assignee "" --priority 4 --force \
  --actor <actor> --append-notes "Detached from completed epic; narrowed to remaining scope."
```

### 4. Defer an explicitly parked `in_progress` bead

```bash
bd -C <repo> update <id> --status deferred --actor <actor> \
  --append-notes "Moved from unassigned in_progress to deferred per operator decision."
```

### 5. Push & readback verification

```bash
bd -C <repo> dolt push
bd -C <repo> list --limit 0 --json
git -C <repo> status --short
```
