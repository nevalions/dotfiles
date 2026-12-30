# Dotfiles

A comprehensive collection of configuration files for a modern development environment using Arch Linux, Wayland, and a Catppuccin color scheme.

## Overview

This repository contains my personal dotfiles, organized and managed using GNU Stow for easy symlinking to the appropriate locations in the home directory. The configuration emphasizes a cohesive development workflow with consistent theming and efficient tooling.

## Quick Start

### Initial Setup
```bash
# Clone the repository
git clone <repository-url> ~/dotfiles
cd ~/dotfiles

# Apply all configurations
stow */

# Install required dependencies
sudo pacman -S zsh git neovim tmux kitty bat fzf

# Install Oh My Zsh
sh -c "$(curl -fsSL https://raw.github.com/ohmyzsh/ohmyzsh/master/tools/install.sh)"

# Install TPM (Tmux Plugin Manager)
git clone https://github.com/tmux-plugins/tpm ~/.tmux/plugins/tpm
```

### Post-Installation Steps
```bash
# Rebuild bat cache for theme support
bat cache --build

# Install tmuxinator for project management
gem install tmuxinator

# Install Powerlevel10k Zsh theme
git clone --depth=1 https://github.com/romkatv/powerlevel10k.git ${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k
```

## Configuration Structure

### Core Components

#### Shell Environment (Zsh + Oh My Zsh)
- **Framework**: Oh My Zsh with Powerlevel10k prompt
- **Features**: Extensive aliases, git workflow shortcuts, Kubernetes tools
- **Key Files**: `zshrc/.zshrc`, `zshrc/.zshenv`, `p10k/.p10k.zsh`

#### Text Editor (Neovim)
- **Configuration**: Lua-based modular setup with Lazy.nvim plugin manager
- **Features**: LSP, completion, git integration, custom keybindings
- **Location**: `nvim/`

#### Terminal Multiplexer (Tmux)
- **Manager**: TPM (Tmux Plugin Manager)
- **Features**: Session persistence, vim navigation, Catppuccin theme
- **Location**: `tmux/`

#### Window Manager (Hyprland)
- **System**: Wayland compositor with optimized settings
- **Theme**: Catppuccin color scheme throughout
- **Location**: `hyprland/`

For an installed Omarchy desktop using Lua configuration, use
[`omarchy-hypr/`](omarchy-hypr/README.md) for the COSMIC-style keybindings and
layout modules. The `hyprland/` package contains a separate legacy `.conf`
setup; choose the package matching the desktop instead of applying both.

### Tool Configurations

| Tool | Description | Location |
|------|-------------|----------|
| **Kitty** | Terminal emulator with GPU acceleration | `kitty/` |
| **Bat** | Cat clone with syntax highlighting | `bat/` |
| **K9s** | Kubernetes cluster management UI | `k9s/` |
| **Atuin** | Shell history management | `atuin/` |
| **Tmuxinator** | Project templating system | `tmuxinator/` |
| **Herdr** | Terminal workspace manager for AI coding agents, with declarative project layouts, `agent-detection/agy.toml` override, and `$factory_*` sidebar tokens | `herdr/` |
| **Herdr App** | Native `herdr-app` desktop config (`settings.json`, `Ctrl+A` prefix `keys.json`, Catppuccin Mocha theme, `agents-plus`, `spaces-plus`, `factory-hq` (`Ctrl+A f` / palette), `factory-decisions` (`Ctrl+A d`), `factory-deployments` (`Ctrl+A r`), `toast-plus`, `main-plus` layout), stowed with `--no-folding` | `herdr-app/` |
| **Factory** | Workday Herdr Agent Factory (`factory-ctl` 2x2 HQ, `[0] Dash` default through `[6] Skills` HQ TUI tabs, `fleet`, `proactive`, `kube-watch`, `agy-watch`/`agy-smoke`, `thinker-watch`, `deliver-pr` Forgejo PR CI/merge workflow, post-merge `release` watcher + `kube-lvl47` deploy trigger & rollout verifier, `wiki` hub/queue, `hq-snapshot` JSON feed for the herdr-app `factory-hq` mod, stats/graphs/experiments/advisor, role prompts, and `jevgate` router); apply with `stow -R --no-folding factory` | `factory/` |
| **Claude skills** | Agent skills stowed into `~/.claude/skills/` | `claude-skills/` |
| **Claude mods** | Claude Code mods (status line under the prompt: dir, model, context, 5h/7d usage, peak hours), loaded in place — not stowed | `claude-mods/` |
| **Antigravity CLI** | Antigravity CLI (`agy`) status line, `osc7577.py`, `agy_proxy.py`, and global `honcho`/`workflow` plugins (mandatory subagents + user-out-of-loop closeout); apply with `stow -R --no-folding agy`; [installation](agy/README.md) | `agy/` |
| **Codex** | Codex instructions, agents and MCP defaults; [installation](codex/README.md) | `codex/` |
| **Codex skills** | Adapted task workflows and skills symlinked into `~/.agents/skills/` | `codex-skills/` |
| **Kimi Code** | Kimi Code CLI global instructions symlinked to `~/.kimi-code/AGENTS.md`; [installation](kimi/README.md) | `kimi/` |
| **Pi** | Pi coding agent config, extensions, launchers, team docs, Honcho CLI, and skills at `~/.pi/agent/`; apply with `stow -R --no-folding pi` | `pi/` |
| **rbw** | Bitwarden CLI (`rbw`) config; apply with `stow -R --no-folding rbw` | `rbw/` |
| **Hermes** | Hermes Agent identity, portable settings, skills and local plugins at `~/.hermes`; [installation](hermes/README.md) | `hermes/` |
| **Git** | Global git ignore (`.claude/worktrees/`, `settings.local.json`) | `git/` |

Most packages only need `stow`. Two configure tools that are **not** in the Arch
repos, so the tool has to exist first or the config has nothing to drive:

| Tool | Install | Notes |
|------|---------|-------|
| **Herdr** | `curl -fsSL https://herdr.dev/install.sh \| sh` | Single binary to `~/.local/bin`. Plugins are installed separately with `herdr plugin install` — see `herdr/.config/herdr/README.md` |
| **Claude Code** | see [claude.com/claude-code](https://claude.com/claude-code) | `stow -R openclaude claude-skills git` links config, skills and agents into `~/.claude/` (which Claude Code creates) and the git ignore into `~/.config/git/`. Never stow `~/.claude` wholesale: Claude Code writes runtime data there, so only per-entry folding is safe. `settings.json` is excluded by `openclaude/.stow-local-ignore` and stays a real local file — Claude Code rewrites it at runtime and `autoMode.environment` is auto-generated reconnaissance naming internal hosts, which must not land in this public repo. Carry portable hook changes into it by hand. Instructions for one machine only go in `~/.claude/CLAUDE.local.md` (imported by the tracked `CLAUDE.md`, never committed) and, for Codex, `developer_instructions` in the local `~/.codex/config.toml`. Mods load from this repo in place: add `"env": {"CLAUDE_CODE_PLUGIN_DIRS": "~/dotfiles/claude-mods/statusline"}` to it (more mods: `:`-separated paths) |

## Key Features

### Development Workflow
- **Git Integration**: Comprehensive aliases and shortcuts
- **FZF Integration**: Fuzzy finding for files and commands
- **Project Management**: Tmuxinator templates for quick project setup
- **Shell History**: Atuin for searchable command history

### Theming
- **Color Scheme**: Catppuccin Mocha across all applications
- **Consistency**: Unified visual experience
- **Customization**: Optimized color palettes for different tools

### Performance Optimizations
- **Lazy Loading**: Neovim plugins loaded on demand
- **Efficient Keybindings**: Vim-inspired navigation everywhere
- **Resource Management**: Optimized startup times

## Directory Structure

```
dotfiles/
├── README.md          # This file
├── AGENTS.md          # Repository agent instructions
├── AGENT-INSTALL.md   # Agent harness installation guide
├── CLAUDE.md          # AI assistant guidance
├── install-agents.py  # Unified agent dotfiles installer
├── validate.py        # Local validation runner
├── .git/              # Git configuration
├── zshrc/             # Zsh shell configuration
├── nvim/              # Neovim configuration
├── tmux/              # Tmux configuration
├── hyprland/          # Window manager settings
├── kitty/             # Terminal emulator config
├── p10k/              # Powerlevel10k prompt config
├── tmuxinator/        # Project templates
├── agy/               # Antigravity CLI config and global plugins
├── codex/             # Codex instructions, agents, MCP defaults
├── codex-skills/      # Shared Codex/agent skills (~/.agents/skills)
├── factory/           # Workday Herdr Agent Factory (factory-ctl)
├── herdr/             # AI agent workspace manager
├── herdr-app/         # Native herdr-app desktop config and mods
├── hermes/            # Hermes Agent identity, settings, skills
├── kimi/              # Kimi Code global instructions
├── openclaude/        # Claude Code config
├── claude-mods/       # Claude Code mods (loaded in place)
├── claude-skills/     # Claude Code agent skills
├── pi/                # Pi coding agent config, extensions, skills
├── rbw/               # Bitwarden CLI (rbw) config
├── git/               # Global git ignore
├── k9s/               # Kubernetes tool config
├── atuin/             # Shell history tool
├── bat/               # Bat configuration
├── docs/              # Reference documentation
├── tests/             # Python and Node test suites
└── [other tools]/     # Additional application configs
```

## Usage

### Managing Configurations
```bash
# Apply specific configuration
stow <directory>

# Remove configuration symlinks
stow -D <directory>

# List all stowed packages
stow -t ~ -v
```

### Antigravity CLI proxy

The shared `agy` wrapper routes the CLI through a SOCKS5h proxy (proxy-side DNS,
proxy variables set only for `agy` and its children, and `NO_PROXY`/`no_proxy`
bypassing loopback, RFC1918 private ranges, `100.64.0.0/10` tailnet, and
`.local` merged with any existing `NO_PROXY`/`no_proxy`). When `AGY_PROXY_URL`
is unset, the wrapper chooses a conflict-free default:

- `socks5h://127.0.0.1:1080` on `bay-claw` or when `xray.service` is active.
- `socks5h://100.64.0.16:1080` when that mesh SOCKS endpoint (`ex-swiss`
  EU-hop US cascade) is reachable, on `archlinux`/`asus-nix`, or when
  `k8s-tunnel.service` owns local port `1080`.
- `socks5h://127.0.0.1:1080` otherwise (failing closed if nothing listens there).

To use a different endpoint, set only the variable in your untracked
`~/.zshrc.local` (sourced before the wrapper):

```zsh
AGY_PROXY_URL='socks5h://proxy.example.net:1080'
```

`socks5://` is accepted and upgraded to proxy-side DNS. Remove any old local
`agy()` wrapper so the shared one applies.

For Factory on Herdr App, verify `whence -w agy` reports `agy: function` in a
fresh Zsh pane, then test an actual request. Already-running agents need to be
relaunched individually when idle; Bash panes and external login browsers do
not use this Zsh wrapper.

### Local validation

Run `python3 validate.py` to check the repository without applying configs or
reloading services. Run a subset with `python3 validate.py stow herdr`.

| Check | Requires | Validates |
|-------|----------|-----------|
| `stow` | GNU Stow | Dry-runs folding packages (`openclaude`, `claude-skills`, `codex-skills`, `git`, `kimi`, `zshrc`) and `--no-folding` packages (`agy`, `factory`, `herdr-app`, `pi`, `rbw`) against a temporary target. This does not check for conflicts in your home directory. |
| `lua` | StyLua | Checks Lua formatting in the checkout. |
| `claude` | Claude Code | Validates each Claude mod and runs its tests. |
| `herdr` | Herdr | Checks the checkout’s `herdr/.config/herdr/config.toml`, not the installed config. |
| `skills` | Python 3 | Validates `codex-skills/.agents/skills/` and `claude-skills/.claude/skills/` symlinks and runs Tier 1 static checks (`lib.skills_eval.run_tier1_static`). |

Missing tools and failed checks produce a nonzero exit status; other requested
checks still run. This repository intentionally has no CI.

### Common Workflows

#### Development Session
```bash
# Start new project with tmuxinator
tmuxinator new project-name

# Navigate with fuzzy finding
fcd  # Change directory
fv   # Edit file
f    # Find file
```

#### Git Workflow
```bash
# Enhanced git aliases (defined in .zshrc)
gaa   # Add all files
gc    # Commit with message
gp    # Push to remote
gco   # Checkout branch
```

## Requirements

### System Dependencies
- **OS**: Arch Linux (or compatible)
- **Shell**: Zsh with Oh My Zsh
- **Display Server**: Wayland
- **Window Manager**: Hyprland

### Package Dependencies
```bash
# Core utilities
pacman -S zsh git neovim tmux kitty fzf bat

# Development tools
pacman -S nodejs npm go python

# Window management
pacman -S hyprland waybar wofi

# Additional tools
pacman -S k9s atuin
```

## Customization

### Adding New Configurations
1. Create directory structure following XDG Base Directory specification
2. Add configuration files to appropriate subdirectory
3. Use `stow <directory>` to create symlinks
4. Test configuration changes

### Theme Customization
- All configurations use Catppuccin color scheme
- Color definitions can be modified in theme files
- Most tools support theme switching

## Troubleshooting

### Common Issues
- **Stow conflicts**: Use `stow -D <directory>` to remove existing symlinks
- **Permission issues**: Ensure proper ownership of configuration files
- **Theme not applying**: Rebuild caches with `bat cache --build`

### Getting Help
- Check individual tool documentation for specific issues
- Verify all dependencies are installed
- Ensure proper stow target directory (~)

## Contributing

This is a personal configuration repository. Feel free to:
- Fork and adapt configurations to your needs
- Submit issues for bug reports or questions
- Suggest improvements through pull requests

This repository intentionally has no CI. Validate affected configurations locally with a stow dry run and the relevant tool checks before merging. Across the home-cluster projects, keep unfinished changes in draft PRs; validate the latest ready PR revision, then the merged `main`/`master` commit. Historical commits do not each need a CI run.

See the [CI/CD workflow guide](docs/ci-cd/README.md) for the shared validation and delivery process.

## License

Personal use. Adapt as needed for your own workflow.
