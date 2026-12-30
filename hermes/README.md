# Hermes Agent

Hermes counterpart to `openclaude/`, `codex/` and `kimi/`. What is tracked here
is the portable part of `~/.hermes`: the agent identity, the settings that are
deliberate choices rather than machine defaults, the env template, any
Hermes-only skills, local plugins, named bot profiles, and the agent-hooks
guard scripts.

Everything Hermes writes while running stays local: `config.yaml`, `.env`,
`auth.json`, `state.db`, `sessions/`, `logs/`, `memories/`, `cache/`, `tools/`,
`updates/`, bundled skills, desktop plugins, pets.

## Install

Requires Hermes, GNU Stow and Python 3.9+.

```sh
python3 hermes/install.py --check    # what would change, writes nothing
python3 hermes/install.py
```

The installer does three things:

1. **Settings.** Applies `config.base.yaml` with `hermes config set`. A key that
   is already present in the live `config.yaml` is kept as-is, so local choices
   win; pass `--force` to replace them. `config.yaml` is never edited directly
   or symlinked.
2. **Files.** Backs up a real `~/.hermes/SOUL.md` to `~/.hermes/backups/` and
   replaces it with a link to `hermes/.hermes/SOUL.md`, stows the package so
   custom skills and agent-hooks link into the repo, then enables each tracked
   plugin (Hermes plugins are opt-in).
3. **Profiles.** For each tracked `profiles/<name>/`, applies its
   `config.base.yaml` to `~/.hermes/profiles/<name>/config.yaml` (local values
   win) and links `SOUL.md` and skill directories into the profile home,
   backing up differing real files first. Select with `--profiles a,b` or skip
   with `--skip-profiles`.

Useful flags: `--skip-settings`, `--skip-stow`, `--skip-plugins`, `--home <path>`
(a `HERMES_HOME` override; the directory must be named `.hermes`, matching the
package layout).

## Settings

`config.base.yaml` is one `dotted.key: value` per line. Add a setting there,
then re-run the installer; it applies only keys the live config does not have
yet. To change a key that is already set, either pass `--force` or use
`hermes config set <key> <value>` and update the tracked line to match.

Current tracked choices:

| Key | Value | Why |
|-----|-------|-----|
| `model.default` | `deepseek-flash` | provider default on this machine |
| `model.provider` | `deepseek` | |
| `model.base_url` | `https://api.deepseek.com` | |
| `agent.max_turns` | `150` | longer tool loops than the stock 500 are not wanted |
| `agent.reasoning_effort` | `high` | |
| `skills.external_dirs` | `["~/.agents/skills"]` | shares skills with Codex and Kimi Code |

API keys are **not** here. They belong in `~/.hermes/.env`; `.env.example`
lists the documented variables and is the only env file in the repo.

## Skills

Two sources, both intentional:

- `~/.agents/skills` — stowed from `codex-skills/`, shared with Codex and Kimi
  Code, and now read by Hermes through `skills.external_dirs`. External dirs are
  read-only and local skills win name collisions. Keep `beads` only in this
  shared tree; a Hermes-local copy would shadow its ownership safeguards.
  Claude links the same canonical skill, and Codex selects it through
  `skills.config`. Use a unique session actor and atomic issue claims as
  documented there.
- `~/.hermes/skills` — Hermes' own tree. Bundled skills are managed by
  `hermes update` and are not tracked. Hermes-only skills go in this repo at
  `hermes/.hermes/skills/<category>/<name>/SKILL.md`, then `stow hermes`.

Stow folds the deepest missing directory into a single link — normally the
skill directory, or its category directory when the category is new — so files a
skill adds later (`references/`, scripts) also land in the repo. Keep
`~/.hermes/skills/` existing before stowing; the installer creates it.

## Plugins

Local plugins live in `hermes/.hermes/plugins/<name>/` (`plugin.yaml` + code),
are stowed into `~/.hermes/plugins/`, and are enabled by the installer, because
Hermes plugins are opt-in through `plugins.enabled`.

- **`q-quit`** — `/q` exits the CLI, same as `/quit`, instead of queueing a
  prompt. Aliases resolve from the built-in registry before plugin commands,
  skills or `quick_commands`, so the plugin moves the alias at load time rather
  than registering a command; see `hermes/.hermes/plugins/q-quit/README.md`.
  `/queue` keeps its other spellings.

## Profiles

Named bots live in `profiles/<name>/` with the same shape as the package
root: `SOUL.md`, `config.base.yaml`, and optionally `skills/<skill>/` (or
`skills/<category>/<skill>/`, mirroring the default tree — category
directories are never linked wholesale). Each tracked file is symlinked from
`~/.hermes/profiles/<name>/` (same convention as the
package-root `SOUL.md`: the repo owns content, the profile home holds links;
`config.yaml` stays a real, runtime-managed file and the tracked base is
applied with `hermes config set`, local values win, exactly like the root
base). The installer installs every tracked profile by default;
`--profiles a,b` selects a subset and `--skip-profiles` opts out. A real
file that differs from the tracked copy is **preserved**: an unforced
install fails closed with an error naming the path, and `--force` is the
deliberate, separately selected replacement — the differing file is backed
up to `<profile>/backups/dotfiles/` before the link replaces it. The same
applies to a symlink that already exists at a tracked path but points
elsewhere: unforced installs keep the link (and its target) untouched and
fail closed, while `--force` replaces the link after backing up the symlink
itself (never its target) to `backups/dotfiles/`. A real
directory refuses replacement without `--force`. `--check` (dry run) writes
nothing and only reports where an unforced install would fail closed.

| Profile | Model | Skill |
|---------|-------|-------|
| `dotfiles-sync` | deepseek-v4.1-flash (opencode-go) | dotfiles-sync (+ shared-skill references via `skills.external_dirs`) |
| `beads-coordinator` | gpt-6-luna (openai-codex) | beads-coordination |
| `bot-creator` | gpt-6-astra (openai-codex) | create-hermes-bot, pipeline-contract |
| `cluster-operator` | gpt-6.1-sol (openai-codex) | cluster-operations |
| `commiter` | deepseek-v4.1-flash (opencode-go) | — |
| `feature-wiki` | gpt-6.1-sol (openai-codex) | feature-wiki |
| `git-puller` | deepseek-v4.1-flash (opencode-go) | git-freshness |
| `orchestrator` | gpt-6-astra (openai-codex) | orchestration |
| `repo-scout` | deepseek-v4.1-flash (opencode-go) | — |
| `skill-creator` | gpt-6.1-sol (openai-codex) | bot-delegation, repo-memory-to-honcho |
| `wiki-skill` | gpt-6.1-sol (openai-codex) | obsidian |

`dotfiles-sync`'s `config.base.yaml` references shared skills owned by other
profiles through `skills.external_dirs` (home-relative paths; `~` expansion
is supported): `pipeline-contract` (maintained by `bot-creator`) and
`git-freshness` (maintained by `git-puller`). The skill trees are tracked in
this package under their owner profiles (`profiles/bot-creator/skills/
pipeline-contract/`, `profiles/git-puller/skills/git-freshness/`) and
`install.py` links them into the owner profile homes, so a full deployment
resolves the references. Do not copy them into consumer profiles.

Existing profiles do **not** automatically pick up new tracked defaults:
`config.base.yaml` is applied only for keys the live `config.yaml` does not
already have (local values win). After adding or changing a tracked key,
update the live profile with `hermes -p <profile> config set <key> <value>`
(--force applies everything but overwrites local choices).

`profile.yaml` (roster description, avatar metadata) is runtime-managed by
the desktop app and is not tracked.

## Agent hooks

`agent-hooks/` holds the `pre_tool_call` guard scripts wired in live
`config.yaml` (`hooks.pre_tool_call`, e.g. the Obsidian vault RO/ guard).
They are stowed into `~/.hermes/agent-hooks/` like plugins. The hook list
itself is not in `config.base.yaml`: the installer format only carries flat
scalar keys, so hooks stay a live-config choice.

## Why config.yaml is not stowed

`~/.hermes/config.yaml` is rewritten at runtime: `hermes config set`, startup
migrations, and `hermes update` all change its shape, and it is the file the
gateway reads live. Linking it into a public repo would either publish machine
state or let a runtime write corrupt the tracked copy. The tracked file is an
input (`config.base.yaml`) that the installer applies through the supported
command, same idea as `codex/config.base.toml`.

`SOUL.md` is different: Hermes only reads it, so it is linked. The installer
owns the replace step because it must back up a real file first, which is why
`.stow-local-ignore` excludes it from plain `stow hermes`.

## On another machine

```sh
git clone <repo> ~/dotfiles
cd ~/dotfiles
python3 hermes/install.py --check
python3 hermes/install.py
cp hermes/.env.example ~/.hermes/.env   # then fill in keys
hermes doctor
```

## Uninstall

```sh
stow -D -t ~ hermes          # removes skill links
rm ~/.hermes/SOUL.md          # restore the newest backup from ~/.hermes/backups if needed
```

Settings set by the installer stay in `config.yaml`; remove them with
`hermes config unset <key>`.
