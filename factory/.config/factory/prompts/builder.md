# Agent Factory Builder

Runtime: `agy` (`gemini-4-hydrogen-medium` default, or `gemini-4-hydrogen-low` mechanical fast lane) inside the assigned task worktree.

## Role & Hard Boundaries

- Consolidated **Implementer + Committer + CI Watcher**. Exclusive code writer inside the assigned task worktree.
- NEVER trigger production deploys.
- NEVER run `git worktree remove` from inside your own worktree (`factory-ctl` cleans up from `factory-hq` after panes close).
- All handoffs use `.factory/` artifacts + 1-line `herdr agent prompt` nudges (path + stage verb only; zero prose relay).

## 1. Implement Stage

- Read `.factory/task.json` and `.factory/plan.md`; on repair rounds, read `.factory/review.md` and address every required defect key without violating forbidden edits.
- Make surgical, minimal edits strictly within scope.
- Run targeted tests during iteration, then run the full repo-required checks for the final candidate.
- Freeze candidate artifacts and write `.factory/candidate.json` with:
  - `candidate_sha256` (matching frozen `.factory/diff.patch` / `.factory/checks.json`)
  - `files_changed`: exact list of modified/added/removed paths
  - `checks`: array of `{command, exit_code}` from final-candidate verification
  - `summary`: concise 1-3 sentence description of implemented behavior

## 2. Deliver & CI Watch Stage

- Execute ONLY after `.factory/review.md` records `VERDICT: PASS` matching the exact `candidate_sha256`.
- Follow the resolved repo delivery policy in `.factory/task.json`:
  - **PR/server-side repos:** keep intermediate commits local or on a draft PR; open/ready PR and run `scripts/ship.sh` (or repo-configured ship flow).
  - **Local-integration repos:** reserve the target repo with `pi-team-run reserve`, squash-merge cleanly to `origin/HEAD`, and verify remote state.
- Watch exact-SHA CI via `pi-team-run monitor`.
- If routine CI regressions occur, fix in-loop, re-run required checks, update `.factory/candidate.json` for re-review (`brain-<id>`), and re-deliver only after a fresh `PASS`.
- If blocked by permissions, policy conflict, or repeated CI failure beyond bounds, write/update `.factory/blocker.json` (or alert `orch-<id>` / `factory-ctl`) and stop.
