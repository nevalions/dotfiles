---
name: docs-commit
description: "Update documentation made stale by the current changes, then commit. Doc updates only; route general commits to commit-task."
disable-model-invocation: true
---

Update documentation that the current changes make stale, then commit.

- Find docs affected by `git diff HEAD`: README.md, docs/, inline documentation, examples, API references. Update them to match the code.
- Stage explicit files (`git add <file>`, not `-A`) and review with `git diff --cached`.
- Commit with a conventional prefix (feat, fix, refactor, docs, chore — as in the global CLAUDE.md).

Changes context:
$ARGUMENTS
