# Antigravity CLI (`agy`)

Custom status line script for [Antigravity CLI](https://antigravity.google/docs/cli/statusline),
matching the context and quota usage layout used in `claude-mods/statusline`,
`codex`, and `pi`.

## Install

Requires GNU Stow and Python 3.

```sh
stow --no-folding agy
```

This links `~/.gemini/antigravity-cli/statusline.py` without folding
`~/.gemini/antigravity-cli/` into a symlink, so Antigravity CLI's own runtime
directories (`brain/`, `conversations/`, `daemon/`, `settings.json`) remain
outside the repository.

Merge tracked non-secret defaults (`"editorMode": "vim"`, `"vimInsertFirst": true`,
`"altScreenMode": "always"`) into `~/.gemini/antigravity-cli/settings.json` and
Vim Insert-mode submit bindings (`vim.insert.insert_newline` without `"enter"`,
`vim.insert.submit` including `"enter"`, keeping `Shift+Enter`, `Alt+Enter`,
and `Ctrl+J` for newlines) into `~/.gemini/antigravity-cli/keybindings.json`
without overwriting existing keys:

```sh
python3 agy/install.py
```

`factory-ctl fleet sync-dotfiles` runs `agy/install.py` automatically after stowing `agy`.

Interactive `agy` sessions launched from `zshrc` also route through sibling
`agy_nav.py` to translate standalone `j`/`k` (and `h`/`l` where `←/→` or
`→/enter` hints appear) into arrow keys strictly on active menu/decision
footers, preserving normal `j`/`k` typing in prompts, Vim Insert mode,
`/` command popups, `/agents`, `/tasks`, `/resume`, and `/config` search.
Set `AGY_VIM_NAV=0` to bypass the wrapper.

Enable the script inside `agy`:

```text
/statusline ~/.gemini/antigravity-cli/statusline.py
```

Or add the `statusLine` block directly to `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "~/.gemini/antigravity-cli/statusline.py"
  }
}
```

Set `"stack_with_default": true` inside `"statusLine"` if you also want the
built-in Antigravity status line rendered above it.

## Output

Single line when `terminal_width` fits, splitting cleanly onto two lines in
narrow panes:

```text
dotfiles (main*) | Gemini Helium (High) | [▓▓▓▓▓░░░░░] 145k (57%) | Σ 210k $0.42 | 5h [▓▓░░░] 43% ↻2h10m | 7d [░░░░░] 12% ↻3d3h
```

- **Directory & branch**: current folder basename, plus VCS branch and `*` when dirty.
- **Model & effort**: active model display name and reasoning effort, plus compact `[plan]` / `[auto]` / `[edits]`, Vim mode, and active subagent/task badges when active.
- **Context window**: 10-cell bar (`▓`/`░`) with `used (pct%)` (exact `current_usage` tokens and compaction-aligned `used_percentage`), falling back to `used/window` when `used_percentage` is absent or `0` (or `used` when `context_window_size` is `0`), and `pct%` when `current_usage` is unavailable, turning yellow at 50% and red at 75%.
- **Current session usage**: cumulative tokens (`Σ`) and estimated USD spend when reported.
- **Limits**: active 5-hour (`5h`) and weekly (`7d`) quota bars (`used %` + `↻` reset countdown), turning yellow at 70% and red at 90%, plus positive AI credit balances when present.

## Session Resume (`herdr-core` / `herdr-app`)

`statusline.py` invokes sibling `osc7577.py` on every render to emit an OSC 7577 resume report directly to the ancestor `agy` process's controlling PTY when `OSC7577_TOKEN` is present. This allows `herdr-core` (`hc`) and `herdr-app` to automatically relaunch active `agy` sessions with `--resume <session_id>` in their original workspace panes after a server or desktop restart.

For hosts where `statusLine` is disabled, you can optionally register `osc7577.py --hook` in `~/.gemini/config/hooks.json` (the script reads hook JSON from stdin, emits OSC 7577 best-effort, and writes `{}` to stdout).

## Honcho & Workflow Plugins

`stow --no-folding agy` also links:

- `~/.gemini/config/plugins/honcho/` (`plugin.json`, `rules/AGENTS.md`, `mcp_config.json`, `mcp_server.py`), exposing `honcho_honcho/{honcho_profile,honcho_context,honcho_search,honcho_reasoning,honcho_conclude}` to `agy`.
- `~/.gemini/config/plugins/workflow/` (`plugin.json`, `hooks.json`, `model_guard.py`, `rules/AGENTS.md`), enforcing proactive subagent delegation (`invoke_subagent` / `run_workflow`) on non-trivial chats, globally blocking/rewriting `Gemini Hydrogen` and `flash`/`flash_lite` subagent/swarm/workflow aliases to `Gemini Helium` via a `PreToolUse` hook, pre-task Honcho/Wiki recall, and standing user-out-of-loop closeout (validate, commit, squash-merge, push, `factory-ctl fleet sync-dotfiles` across nodes, Wiki `RW/` update, and Honcho readback-verified conclude).

`mcp_config.json` is secret-free and defaults to `http://100.64.0.16:18000` (bypassing `HTTP_PROXY`/`HTTPS_PROXY` for `100.64.0.0/10`, RFC1918, and loopback hosts). At runtime, `mcp_server.py` resolves `HONCHO_API_KEY` from:

1. `HONCHO_API_KEY` in the environment
2. Owner-only (`0600`) `~/.config/factory/.env`, `~/.honcho/.env`, or `~/.codex/.env`
3. `~/.honcho/config.json` (`apiKey`, `auth.apiKey`, or `hosts.{agy,antigravity,pi,hermes}.apiKey`)
4. `rbw get "Honcho Codex"` when `rbw unlocked` succeeds
