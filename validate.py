#!/usr/bin/env python3
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CHECKS = ("stow", "lua", "claude", "herdr")
REQUIRED_BINARIES = {
    "stow": "stow",
    "lua": "stylua",
    "claude": "claude",
    "herdr": "herdr",
}


def run(command, *, cwd=ROOT, env=None):
    print(f"+ {' '.join(command)}", flush=True)
    try:
        return subprocess.run(command, cwd=cwd, env=env, check=False).returncode == 0
    except OSError as error:
        print(f"Could not run {command[0]}: {error}", file=sys.stderr)
        return False


def validate(check):
    if check == "stow":
        with tempfile.TemporaryDirectory(prefix="dotfiles-stow-") as target:
            env = {**os.environ, "HOME": target}
            return run(
                ["stow", "--simulate", "--dir", str(ROOT), "--target", target,
                 "openclaude", "claude-skills", "git", "zshrc"],
                cwd=target,
                env=env,
            ) and run(
                ["stow", "--simulate", "--no-folding", "--dir", str(ROOT), "--target", target,
                 "agy", "factory", "herdr-app", "rbw"],
                cwd=target,
                env=env,
            )
    if check == "lua":
        return run(["stylua", "--check", "."])
    if check == "claude":
        mods = sorted(ROOT.glob("claude-mods/*/.claude-plugin/plugin.json"))
        if not mods:
            print("No Claude mods found", file=sys.stderr)
            return False
        results = []
        for manifest in mods:
            mod = str(manifest.parents[1].relative_to(ROOT))
            results.append(run(["claude", "plugin", "validate", mod]))
            results.append(run(["claude", "plugin", "test", mod]))
        return all(results)
    return run(
        ["herdr", "config", "check"],
        env={**os.environ, "HERDR_CONFIG_PATH": str(ROOT / "herdr/.config/herdr/config.toml")},
    )


def main():
    parser = argparse.ArgumentParser(description="Run local dotfiles checks without applying configs.")
    parser.add_argument("checks", nargs="*", metavar="CHECK", help=f"{' | '.join(CHECKS)} (default: all)")
    args = parser.parse_args()
    for check in args.checks:
        if check not in CHECKS:
            parser.error(f"unknown check: {check}")
    selected = list(dict.fromkeys(args.checks or CHECKS))
    explicit = bool(args.checks)
    failed = []
    skipped = []
    ran = 0
    for check in selected:
        binary = REQUIRED_BINARIES[check]
        if not explicit and shutil.which(binary) is None:
            print(f"SKIP: {check} ({binary} not found on PATH)", flush=True)
            skipped.append(check)
            continue
        ran += 1
        if not validate(check):
            failed.append(check)
    if failed:
        print(f"Failed checks: {', '.join(failed)}", file=sys.stderr)
        return 1
    if ran == 0:
        print(f"No checks ran (skipped: {', '.join(skipped)}).", file=sys.stderr)
        return 1
    if skipped:
        print(f"Passed available checks (skipped: {', '.join(skipped)}).")
    else:
        print("All requested checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
