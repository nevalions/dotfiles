#!/usr/bin/env bash
# scripts/beads-sync.sh {pull|push} [rewrite-mode] — carry the beads tracker.
#
# ONE implementation, byte-identical in every beads repo on this machine.
# Verify with:  md5sum ~/code/*/scripts/beads-sync.sh ~/ansible/scripts/beads-sync.sh
#
# WHY IT IS SHARED
# This logic used to be inlined in each repo's hooks, which drifted into five
# variants. A single fleet-wide change then needed five separate patches, and
# on 2026-08-21 the one variant that differed was exactly where a `set -e` bug
# survived a first sweep and shipped: a bare `out="$(cmd)"; rc=$?` aborts the
# hook when cmd fails — the assignment IS the failing command and rc=$? is
# never reached — so a rejected push produced no output at all. Hooks are now
# thin shims that call this file, so the next fix is one file, one review.
#
# WHY THE TRACKER NEEDS HOOKS AT ALL
# Issues live in .beads/embeddeddolt and travel over refs/dolt/data, a
# transport git never touches. That directory is gitignored, so a tracker
# arbitrarily far behind its remote still leaves `git status` clean and nothing
# warns you. The only tell is commits naming issue IDs this clone never saw.
#
# THREE RECEIVE MOMENTS, none implying another:
#   post-merge    a pull that MERGES — including a fast-forward under
#                 pull.rebase=true, because git rewrites no commit
#   post-rewrite  a pull that REBASES local commits; post-merge never fires
#   SessionStart  neither: code already current, so no git hook runs at all
#
# CONTRACT: never fails the git operation. post-merge and post-rewrite run
# AFTER it has landed, so reporting a working `git pull` as broken would be a
# lie. Always exits 0.
#
# KNOBS
#   BEADS_SKIP_PULL=1      BEADS_PULL_TIMEOUT=30   (default 120s)
#   BEADS_SKIP_PUSH=1      BEADS_PUSH_TIMEOUT=30   (default 120s)
#   BEADS_QUIET=1          suppress the success line only — never a problem.
#                          Used by SessionStart hooks, which fire every session
#                          and would otherwise announce a no-op each time.
set -uo pipefail

MODE="${1:-pull}"
REWRITE="${2:-${PRE_COMMIT_REWRITE_COMMAND:-}}"
# `--quiet` as either argument, for callers that pass it positionally.
case " ${1:-} ${2:-} " in *" --quiet "*) BEADS_QUIET=1 ;; esac
[ "$MODE" = "--quiet" ] && MODE=pull
[ "$REWRITE" = "--quiet" ] && REWRITE=""

# Success is the boring case; a problem always prints.
say_ok() { [ -n "${BEADS_QUIET:-}" ] || echo "$1"; }

command -v bd >/dev/null 2>&1 || exit 0
ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
[ -d "$ROOT/.beads" ] || exit 0
cd "$ROOT" || exit 0

# post-rewrite fires for `rebase` AND `amend`. An amend rewrites one local
# commit, so no upstream work can have arrived — pulling is a round-trip for
# nothing. Anything that is not an amend proceeds (a bare post-merge passes no
# mode at all).
[ "$REWRITE" = "amend" ] && exit 0

# Bound every network call. Unbounded, a hung bd stalls the git operation with
# no way out. `timeout` returns 124, which is why the status is captured on the
# assignment line: inside an elif chain `$?` belongs to the preceding test.
#
# `-k`: a bd waiting on another bd's database lock ignores SIGTERM (measured
# 2026-10-28). Without the follow-up KILL, `timeout` returned but bd lived on,
# holding the lock and a Forgejo ssh session; a few of those OOMKilled the
# Forgejo sshd (kube-sco1). A KILL'd command makes `timeout` return 137.
_pull_timeout="${BEADS_PULL_TIMEOUT:-120}"
_push_timeout="${BEADS_PUSH_TIMEOUT:-120}"
if command -v timeout >/dev/null 2>&1; then
  bd_pull() { timeout -k 10 "$_pull_timeout" bd dolt pull 2>&1; }
  bd_push() { timeout -k 10 "$_push_timeout" bd dolt push 2>&1; }
else
  bd_pull() { bd dolt pull 2>&1; }
  bd_push() { bd dolt push 2>&1; }
fi

# Divergent edits to DIFFERENT issues merge fine. Divergent edits to the SAME
# issue wedge Dolt: neither pull nor push works and `bd list` keeps serving the
# stale local value, so the tracker looks healthy while it is frozen. bd cannot
# repair this — `bd sql` is unsupported in embedded mode.
report_wedged() {
  echo "beads: bd dolt pull hit a CONFLICT — the tracker is WEDGED"
  echo "       'bd list' keeps showing stale local values until this is fixed"
  echo "       1. bd export -o /tmp/wedged.jsonl   (capture local state first)"
  echo "       2. kube-lvl47/scripts/beads-conflict-resolve.sh"
  echo "       do NOT 'bd dolt push --force' — it deletes the remote's issues"
}

timed_out() { [ "$1" -eq 124 ] || [ "$1" -eq 137 ]; }

# What to show of a failed bd call. A bare `tail -3` showed only bd's generic
# `hint:` lines (configure credentials, ssh-add …), which point at auth for
# every failure — a lock and an sshd outage both read as a key problem
# (2026-10-28). The cause is the `Error:` line plus the one after it (git's
# own reason, e.g. "Connection ... timed out"); fall back to the tail when
# there is none.
show_error() {
  local body
  body="$(printf '%s\n' "$1" | grep -vE '^(hint:|Warning: )' | grep -v '^[[:space:]]*$')"
  if printf '%s\n' "$body" | grep -q '^Error:'; then
    printf '%s\n' "$body" | grep -m1 -A1 '^Error:' | sed 's/^/       /'
  else
    printf '%s\n' "$body" | tail -3 | sed 's/^/       /'
  fi
  if printf '%s' "$1" | grep -q 'locked by another dolt process'; then
    echo "       another bd holds this clone's database (an agent, a hook, a"
    echo "       second sync) — not a remote or credential problem; retry once"
    echo "       it exits: pgrep -af 'bd '"
  fi
}

do_pull() {
  [ -n "${BEADS_SKIP_PULL:-}" ] && return 0
  local out rc
  out="$(bd_pull)"; rc=$?
  if [ "$rc" -eq 0 ]; then
    say_ok "beads: issue state matches the remote"
  elif timed_out "$rc"; then
    echo "beads: bd dolt pull timed out after ${_pull_timeout}s — issue state may be stale"
  elif printf '%s' "$out" | grep -qi 'conflict'; then
    report_wedged
    show_error "$out"
  else
    echo "beads: bd dolt pull FAILED — issue state may be stale"
    show_error "$out"
  fi
}

do_push() {
  [ -n "${BEADS_SKIP_PUSH:-}" ] && return 0
  local out rc pull_out pull_rc
  out="$(bd_push)"; rc=$?

  if [ "$rc" -eq 0 ]; then
    say_ok "beads: tracker state is on the remote"
    return 0
  fi

  # A timeout means the remote is unresponsive, not that we are behind it.
  # Retrying would just stall for the bound a second time.
  if timed_out "$rc"; then
    echo "beads: bd dolt push timed out after ${_push_timeout}s — issues stay on this machine"
    show_error "$out"
    return 0
  fi

  # Almost always non-fast-forward: another machine published since this clone
  # last pulled. Printing "run bd dolt pull, then push again" and moving on is
  # what let a sibling repo sit five days behind — the advice lands under a
  # successful-looking line and reads as noise. Do the advice instead.
  echo "beads: bd dolt push failed — pulling remote tracker state and retrying…"
  show_error "$out"

  pull_out="$(bd_pull)"; pull_rc=$?
  if [ "$pull_rc" -ne 0 ]; then
    if printf '%s' "$pull_out" | grep -qi 'conflict'; then
      report_wedged
    else
      echo "beads: bd dolt pull also failed — issues stay on this machine"
    fi
    show_error "$pull_out"
    return 0
  fi

  out="$(bd_push)"; rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "beads: tracker state is on the remote (after pull)"
  else
    echo "beads: still failing after a clean pull — issues stay on this machine"
    show_error "$out"
  fi
}

case "$MODE" in
  pull) do_pull ;;
  push) do_push ;;
  *)    echo "beads-sync.sh: unknown mode '$MODE' (expected pull|push)" >&2 ;;
esac

exit 0
