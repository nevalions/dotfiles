# Codex skills

The tracked skills in `codex-skills/.agents/skills/` (25 total — adapted from
`claude-skills`, shared infrastructure/factory skills, and the upstream Beads
skill) are stowed to `~/.agents/skills`. Install with `python3 codex/install.py`
from the repo root, or `stow codex-skills` for a fresh skills-only installation.
Use the installer to migrate an existing installation made with `--no-folding`;
Codex 0.160.0 requires regular skill files under the linked skills root for
discovery.

Use `$work`, `$create`, `$commit-task`, `$pr`, `$merge`, `$docs-commit`, `$search`,
`$triage`, `$scan-security`, `$check-agents`, `$shell-history`, `$tools-audit`,
`$herdr`, `$beads`, `$beads-hygiene`, `$claude-to-codex`, `$codex-to-kimi`, `$factory-audit`,
`$find-skills`, `$honcho-save`, `$kube-bump-and-deploy`, `$kube-onboard-app`,
`$repo-init`, `$reverse-engineer-anything`, and `$typesafe-ai`, or describe the
matching task in plain language. Supply the task id or topic in the prompt. Ten
local workflow skills (`check-agents`, `commit-task`, `create`, `docs-commit`,
`merge`, `pr`, `scan-security`, `tools-audit`, `triage`, `work`) enable
automatic selection in `agents/openai.yaml` (`allow_implicit_invocation: true`)
with scoped descriptions. Claude-only Fork/Plan/model frontmatter is removed; each
skill carries a model/effort recommendation and escalation criteria where
applicable. Shared task and plugin routes live at `~/.codex/model-policy.md`.
Native profiles and custom agents apply model choices; skill prose does not
switch the parent model. `$claude-to-codex` and `$codex-to-kimi` preserve model
intent in cross-harness migrations.

Tasks needing file inspection, tools, edits or external research automatically
delegate by workload across code, research, documentation, debugging, review,
operations, data and design. Short
conversational and status responses may stay direct when they need no new
domain work. Routine inventory and file lookups also delegate; related small
steps use one worker. Workers execute directly; the parent coordinates,
integrates and verifies. Luna low handles routine
mechanical work, Terra medium scoped phases, Sol medium integration and synthesis,
Sol high complex review/debugging, and Astra high the hardest reasoning. Unknown
tasks and unclassified children default to Sol medium; explicit user model choices
take precedence.
Scoped phases include bounded fixes with clear requirements/checks, prose from
supplied material, screenshot/chart interpretation and defined browser workflows.
Use `codex -p scoped` for a new CLI session or explicit Terra medium on a general
child with fresh or limited context. Named explorer/git-workflow/watch_ci roles
stay Luna low and code-reviewer stays Sol high; their files can override spawn
model settings. Spawning Astra requires explicit user permission.
General agents with explicit model/effort settings provide the fallback when
named roles are unavailable or their settings do not match the task.

Commit, branch push/preparation and merge requests retain the Luna-low Git
executor, including plain-language requests without `$`. Conflicts or failed
checks return to the parent; dependent Git stages stay sequential and only
requested actions run. Automatic skill selection and delegation preserve
action authorization and permissions. Install the full Codex package for persistent
routing and agent defaults; skill-only installation supplies recommendations
without configuring those defaults. Context overhead means routing does not
guarantee cost savings.

These are reviewed variants, not automatic mirrors. Update both versions when
changing shared workflow behavior. The Codex Herdr skill allows selection from
task context inside Herdr (`HERDR_ENV=1`); controlling existing panes or agents
owned by the user or other sessions still requires explicit instructions. Its
upstream pin is in `claude-skills/README.md`.
The Codex tools-audit scanner reads Codex JSONL sessions and prints inventory
and tool counts without conversation content or credentials.

## Tracked skills inventory

| Skill | Focus |
|-------|-------|
| `beads` | Upstream Dolt-powered `bd` issue tracker workflow (vendored below) |
| `beads-hygiene` | Read-only-by-default Beads (`bd`) hygiene, reconciliation, and authorized cleanup (including `[cve-lever]` triage) |
| `check-agents` | Global and project `AGENTS.md` / instruction scope verification |
| `claude-to-codex` | Add or refresh a Codex companion alongside existing Claude Code config |
| `codex-to-kimi` | Add or refresh a Kimi Code companion alongside existing Codex config |
| `commit-task` | Commit repository changes for a `bd` issue (commit-only) |
| `create` | Create or record a single `bd` issue |
| `docs-commit` | Update affected documentation and commit |
| `factory-audit` | Read-only Workday Herdr Agent Factory pipeline, telemetry, and Jev audit |
| `find-skills` | Discover and install skills from the open ecosystem via `npx skills` |
| `herdr` | Inspect or control Herdr panes, tabs, workspaces, and pane-based agents |
| `honcho-save` | Save verified durable findings to Honcho with confirmed readback |
| `kube-bump-and-deploy` | Bump and deploy Helm charts or container image pins in `kube-lvl47` |
| `kube-onboard-app` | Onboard a new application across `ci-images`, Harbor, `kube-lvl47`, and DNS |
| `merge` | Local squash-merge into the default branch and push |
| `pr` | Feature-branch-only push and PR preparation |
| `repo-init` | Initialize a Git + Forgejo repository with 4-point `bd` sync and CI conventions |
| `reverse-engineer-anything` | Reverse engineer packaged/binary/Electron/browser targets or AgentEnv bundles |
| `scan-security` | Repository security scan / review (remediation and filing require authorization) |
| `search` | Web-backed research via Perplexity (`plan`, `ecosystem`, `security` modes) |
| `shell-history` | Query actual fleet/local command execution via the atuin MCP server |
| `tools-audit` | Read-only audit of installed Codex skills, agents, MCP servers, plugins, hooks |
| `triage` | Read-only Forgejo branch, PR, issue, and CI triage |
| `typesafe-ai` | Build, review, or debug TypeSafe (`Jev`) typed-question integrations |
| `work` | Implement, investigate, or fix a specific `bd` issue |

## Beads

The Codex-compatible Beads skill is vendored from
[`gastownhall/beads` v1.3.1](https://github.com/gastownhall/beads/tree/c1c4b642ac1c08d8c828007a1c2f96e47e43ef7c/plugins/beads/skills/beads),
commit `c1c4b642ac1c08d8c828007a1c2f96e47e43ef7c`, matching the client pinned in
`beads/install.py`. Its complete upstream resources and MIT license are included.
The upstream skill metadata still says 0.60.0; use the installed client's
`bd prime` and `bd <command> --help` for current command guidance. The existing
local workflow rules govern authorization, issue closure and Git stages.

Run `python3 beads/install.py` to install the checksum-pinned client, then
`python3 codex/install.py --skip-plugins` to deploy local skills. Installing this
skill does not initialize a tracker, migrate a database, or install hooks.
It will be available on the next Codex turn after installation.
