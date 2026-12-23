# Claude skills

Agent skills for Claude Code, stowed into `~/.claude/skills/`.

```bash
stow -t ~ claude-skills
```

Stow folds into the existing `~/.claude/skills/`, so only the skills listed here
are symlinked; skills installed by other means are left untouched.

Skills load into every session, so an upstream edit is a silent change to agent
behaviour with no review prompt. Vendored skills are therefore committed to this
repo and pinned below. Git is the review gate.

## Local skills

Written here rather than vendored, so there is no upstream to pin.

| Skill | Purpose | Added |
|-------|---------|-------|
| `shell-history` | Query the atuin shell-history database through the atuin MCP server: what was actually executed, on this machine and on every host that syncs, with exit codes and agent intent. | 2026-08-31 |
| `work`, `create`, `commit-task` | bd (beads) issue workflow: start, file, commit-and-close. | 2026-09-03 |
| `pr`, `merge`, `docs-commit` | Solo-owner git flow: prepare a feature branch, squash-merge to the default branch, update docs before committing. | 2026-09-03 |
| `search` | Perplexity-backed research; `plan`, `security` and `ecosystem` modes, each with a fixed output shape. | 2026-09-03 |
| `triage`, `scan-security`, `check-agents`, `tools-audit` | Read-only Forgejo triage, Semgrep scan filed to bd, instruction-file canary check, Claude Code setup/transcript audit. | 2026-09-03 |

`renovate-triage` stays outside this repo on purpose: it names hosts and
internal paths.

## Shared symlinked skills

Symlinked into `codex-skills/.agents/skills/` so Claude Code, Codex, and AGY share one reviewed copy:

| Skill | Purpose | Source |
|-------|---------|--------|
| `beads` | Dolt-powered `bd` issue tracker workflow, dependencies, and compaction recovery. | `codex-skills/.agents/skills/beads` |
| `beads-hygiene` | Read-only-by-default Beads (`bd`) hygiene, reconciliation, and authorized cleanup (including `[cve-lever]` triage). | `codex-skills/.agents/skills/beads-hygiene` |
| `factory-audit` | Read-only Workday Herdr Agent Factory pipeline, telemetry, and Jev audit. | `codex-skills/.agents/skills/factory-audit` |
| `kube-onboard-app` | Onboard a new application across `ci-images`, Harbor, `kube-lvl47`, and Ansible DNS. | `codex-skills/.agents/skills/kube-onboard-app` |
| `repo-init` | Initialize a Git + Forgejo repository with 4-point `bd` sync and CI conventions. | `codex-skills/.agents/skills/repo-init` |

## Agents

`agents/` holds the global subagent definitions (`code-reviewer`,
`Explore`), stowed into `~/.claude/agents/`
the same way. `Explore` overrides the built-in agent to keep code search on the
cheapest model.

`shell-history` names no host and no address on purpose. The MCP server reads
the local atuin database, so an agent never needs to know where the sync server
is — which keeps this repo, which is public, free of infrastructure detail.

## Vendored skills

| Skill | Upstream | Pinned commit | SKILL.md sha256 | Adopted |
|-------|----------|---------------|-----------------|---------|
| `herdr` | [ogulcancelik/herdr](https://github.com/ogulcancelik/herdr) | `1491b7dd9c992ef0ad2b763f3e450befaf25c47f` | `0786182f02ebf92708e09d82d79e4614d1a9c30bfc337643cc2af1d0fb9db29f` | 2026-07-28 |

Installed by hand rather than via skills.sh: `SKILL.md` sits at the upstream repo
root, so the installer would have copied the whole 42M repository (Rust sources,
`vendor/`, four `package.json` manifests) into the skill directory. Only the
single markdown file is needed.

## Updating a vendored skill

```bash
curl -fsSL https://raw.githubusercontent.com/<upstream>/main/SKILL.md \
  -o claude-skills/.claude/skills/<name>/SKILL.md
git diff                     # read the change before adopting it
sha256sum claude-skills/.claude/skills/<name>/SKILL.md
```

Update the pin above, then commit. Skills are read at session start, so restart
Claude Code to pick up changes.
