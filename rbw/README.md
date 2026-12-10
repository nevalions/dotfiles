# rbw

Helpers and safety wrappers for `rbw` (Bitwarden CLI) to prevent orphaned `pinentry-curses` CPU spin on closed PTYs in headless or agent-driven environments.

## Installation

Stow the package without directory folding:

```bash
stow -R --no-folding rbw
```

Configure `rbw` to use the bounded `rbw-pinentry` wrapper (which does not shadow `/usr/bin/pinentry` for `gpg-agent`):

```bash
rbw config set pinentry rbw-pinentry
```

Optionally enable the periodic user reaper timer as defense in depth:

```bash
systemctl --user daemon-reload
systemctl --user enable --now rbw-pinentry-reap.timer
```

## Components

- **`rbw-env`**: Injects Vaultwarden secrets into a command's environment. By default, runs in headless-safe mode: validates all `VAR=item` specs first, checks `rbw unlocked` with `RBW_TTY` unset, `stdin=/dev/null`, and a bounded timeout (`RBW_ENV_UNLOCK_TIMEOUT`, default `5`s), and runs `rbw get` with `RBW_TTY` unset, `stdin=/dev/null`, stderr redirected to a temp file, and `RBW_ENV_TIMEOUT` (default `10`s). Set `RBW_ENV_ALLOW_PROMPT=1` in an interactive terminal (with both stdin and stderr attached to a TTY) to allow interactive unlock prompts.
- **`rbw-pinentry`**: Bounded Assuan wrapper for `rbw` that enforces a finite timeout (`RBW_PINENTRY_TIMEOUT`, default `60`s; `RBW_PINENTRY_MAX_TIMEOUT`, default `120`s), validates that `--ttyname` points to a live character-device PTY before spawning `pinentry-curses`/`pinentry-tty` (failing closed with Assuan `ERR 83886179` otherwise), and terminates the child immediately if the PTY closes mid-prompt or the parent exits.
- **`rbw-pinentry-reap`**: Current-UID reaper scanning `/proc` for `pinentry`/`pinentry-*` processes with dead `--ttyname` or deleted `/dev/pts/*` fds, unbounded `--timeout 0` past `--max-age` (`120`s), or `ppid == 1` past `--orphan-grace` (`10`s). Supports `--dry-run`.
