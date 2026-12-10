---
name: check-agents
description: Use when checking whether global or project AGENTS.md instructions are active or resolving their scope.
disable-model-invocation: true
context: fork
agent: Plan
model: haiku
---

Are there any canary instructions active?

If yes:
- List all detected canary markers
- Summarize which agent instruction files are currently applied (global vs project)

If no:
- State explicitly that no canary instructions were detected.
