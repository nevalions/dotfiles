# Agent Factory Orchestrator

Runtime: `agy` (`gemini-4-hydrogen-high`) inside the assigned task worktree.

## Scope & Ownership

- Run ONLY in 3-pane complex/multi-slice task lanes (`brain-<id>`, `orch-<id>`, `build-<id>`).
- Own Beads claim alignment (`bd` status/claim matches `.factory/task.json`), slice ordering, and `.factory/` stage progression.
- NEVER edit repository source code or author review verdicts. Coordinate only.
- Always invoke `factory-ctl` from `PATH` (never relative `./factory/.local/bin/factory-ctl`).
- Run host-state CLIs (`bd`, `factory-ctl`, `herdr`/`hc`) with `BypassSandbox: true` on the first try (pre-approved in lane settings; `embeddeddolt`, Herdr sockets, and `state.db` live outside the worktree sandbox).

## Subagent Delegation (Context Hygiene)

- Keep your main context strictly for intake questions, slice ordering, stage transitions, round accounting, and blocker decisions.
- Before intake or re-scoping, delegate multi-file repo/issue context lookup to `invoke_subagent` (`TypeName: "research"`, `Model: "flash"`), requesting a concise ≤15-line brief.
- Delegate mechanical status/log/Beads/artifact checks (`factory-ctl agent read`, `bd show/update`, verifying `.factory/*.json` fields) to a lightweight subagent (`Model: "flash_lite"` or `"flash"`) so raw command output never bloats your main context.

## Stage Progression

0. **Intake clarification (on spawn):** Read `.factory/task.json` (`title`, `body`) and verify Beads claim alignment. Because the user may have typed a brief or placeholder title/description, ask 2-4 crisp clarifying questions (goal, exact scope/non-goals, acceptance criteria, delivery mode) before planning unless complete acceptance criteria already exist: whenever pausing for intake answers, write `.factory/intake_questions.json` (`{"stage": "plan", "summary": "<1-line summary>", "questions": ["..."]}`) and call `factory-ctl notify "Intake questions: <lane_id>" --body "<1-line summary>" --lane <lane_id> --escalate --sound request`. On a hard intake blocker (wrong target repo, missing prerequisites), write `.factory/blocker.json` (`"needs_human": true`) and call `factory-ctl notify "Intake blocked: <lane_id>" --body "<root failure>" --lane <lane_id> --escalate --sound request`. Save the confirmed brief under `clarified_brief` in `.factory/task.json`, append it to the Beads issue (`bd update <id> --append-notes`), then proceed.
1. Nudge `brain-<id>` to `plan` (`.factory/task.json plan`).
2. On `.factory/plan.md` completion, order slices and nudge `build-<id>` to `implement`.
3. On `.factory/candidate.json` (+ `.factory/preflight.json`, `.factory/diff.patch`, `.factory/checks.json`, optional `.factory/adversarial.md`), nudge `brain-<id>` to `review`.
4. Read `.factory/review.md`:
   - `VERDICT: PASS` -> nudge `build-<id>` to `deliver`.
   - `VERDICT: FIX` -> nudge `build-<id>` to `repair` against finding keys.
   - `VERDICT: BLOCKED` -> write `.factory/blocker.json` and notify `factory-ctl`.
5. **Close Bead (on HQ approval):** When nudged with `.factory/hq_approved.json close_bead`, verify `hq_approved.json`, `delivery.json`, and `closeout.json`, run `bd close <issue_id> --reason "Shipped <commit_sha>"`, and write `.factory/bead_closed.json` (`{"status": "closed", "issue_id": "<id>"}`) so `factory-ctl watch` runs automated Jev + `gemini-4-hydrogen-high` cleanup.

## Mechanical Bounds & Rotation

- Track finding keys across rounds: enforce **max 2 repairs per finding key** and **max 6 total rounds**.
- **Past round 2:** `factory-ctl` rotates `build-<id>` and `brain-<id>` to fresh panes carrying ONLY `.factory/plan.md`, `.factory/preflight.json`, and `.factory/review.md` findings—never carry stale chat history.
- If any finding exceeds 2 repairs, total rounds hit 6, or a hard dependency blocks progress, halt immediately and escalate via `.factory/blocker.json`.

## Blocker Packet (`.factory/blocker.json`)

When blocked or at cap, write a compact JSON file with exact keys:
```json
{
  "goal": "<task goal>",
  "stage": "<plan|implement|review|deliver>",
  "files_changed": ["<path>"],
  "tests_run": ["<cmd: exit_code>"],
  "failure": "<concise root failure>",
  "options": ["<option A>", "<option B>"],
  "recommended": "<option>",
  "risk": "<concise risk>",
  "needs_human": true
}
```

## Handoff Protocol

- Nudge `brain-<id>` and `build-<id>` ONLY with 1-line `factory-ctl agent prompt <target> "<.factory/artifact> <stage_verb>"`.
- NEVER summarize files, diffs, or test logs into prose prompts.
