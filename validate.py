#!/usr/bin/env python3
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CHECKS = ("stow", "lua", "claude", "herdr", "skills")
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


def _validate_skills():
    factory_cfg = ROOT / "factory/.config/factory"
    if not (factory_cfg / "lib").is_dir():
        factory_cfg = Path(__file__).resolve().parent / "factory/.config/factory"
    if str(factory_cfg) not in sys.path:
        sys.path.insert(0, str(factory_cfg))
    from lib.skills_eval import run_tier1_static
    from lib.skills_inventory import _load_skill_entry

    flat_skill_roots = [
        ROOT / "codex-skills/.agents/skills",
        ROOT / "claude-skills/.claude/skills",
    ]
    if (ROOT / "pi").is_dir():
        flat_skill_roots.append(ROOT / "pi/.pi/agent/skills")
    if (ROOT / "kimi").is_dir():
        flat_skill_roots.append(ROOT / "kimi/.kimi-code/skills")
    recursive_skill_roots = []
    if (ROOT / "hermes").is_dir():
        recursive_skill_roots.append(ROOT / "hermes/.hermes/skills")
        recursive_skill_roots.extend(sorted((ROOT / "hermes/profiles").glob("*/skills")))
    skill_mds = []
    ok = True

    for skill_root in flat_skill_roots:
        if not skill_root.is_dir():
            print(f"Missing skills directory: {skill_root}", file=sys.stderr)
            ok = False
            continue
        entries = sorted(skill_root.iterdir())
        if not entries:
            print(f"No skills found under: {skill_root}", file=sys.stderr)
            ok = False
            continue
        for entry in entries:
            if entry.is_symlink():
                try:
                    resolved = entry.resolve(strict=True)
                except OSError as exc:
                    print(f"Broken skill symlink {entry}: {exc}", file=sys.stderr)
                    ok = False
                    continue
                if not resolved.is_dir():
                    print(f"Skill symlink does not resolve to directory: {entry} -> {resolved}", file=sys.stderr)
                    ok = False
                    continue
            if entry.is_symlink() or entry.is_dir():
                for nested in sorted(entry.rglob("*")):
                    if nested.is_symlink():
                        try:
                            nested.resolve(strict=True)
                        except OSError as exc:
                            print(f"Broken nested symlink {nested}: {exc}", file=sys.stderr)
                            ok = False
                skill_md = entry / "SKILL.md"
                if not skill_md.is_file():
                    print(f"Missing SKILL.md in {entry}", file=sys.stderr)
                    ok = False
                    continue
                skill_mds.append((skill_root, skill_md))

    for skill_root in recursive_skill_roots:
        if not skill_root.is_dir():
            print(f"Missing skills directory: {skill_root}", file=sys.stderr)
            ok = False
            continue
        for nested in sorted(skill_root.rglob("*")):
            if nested.is_symlink():
                try:
                    nested.resolve(strict=True)
                except OSError as exc:
                    print(f"Broken nested symlink {nested}: {exc}", file=sys.stderr)
                    ok = False
        found = sorted(p for p in skill_root.rglob("SKILL.md") if p.is_file())
        if not found:
            print(f"No SKILL.md files found under: {skill_root}", file=sys.stderr)
            ok = False
            continue
        for skill_md in found:
            skill_mds.append((skill_root, skill_md))

    if not skill_mds:
        print("No SKILL.md files found to validate", file=sys.stderr)
        return False

    for source_root, skill_md in skill_mds:
        loaded = _load_skill_entry(skill_md, tier="local", source_root=source_root)
        if loaded is None:
            print(f"Failed to parse skill metadata: {skill_md}", file=sys.stderr)
            ok = False
            continue
        res = run_tier1_static(loaded)
        findings = res.get("findings") or []
        if findings or res.get("verdict") != "pass":
            print(f"Tier 1 static check failed for {skill_md}: {findings}", file=sys.stderr)
            ok = False

    if ok:
        print(f"+ skills tier1 static check ({len(skill_mds)} skills passed)", flush=True)
    return ok


def validate(check):
    if check == "stow":
        with tempfile.TemporaryDirectory(prefix="dotfiles-stow-") as target:
            env = {**os.environ, "HOME": target}
            return run(
                ["stow", "--simulate", "--dir", str(ROOT), "--target", target,
                 "openclaude", "claude-skills", "codex-skills", "git", "kimi", "zshrc"],
                cwd=target,
                env=env,
            ) and run(
                ["stow", "--simulate", "--no-folding", "--dir", str(ROOT), "--target", target,
                 "agy", "factory", "herdr-app", "pi", "rbw"],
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
    if check == "skills":
        return _validate_skills()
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
        binary = REQUIRED_BINARIES.get(check)
        if binary is not None and not explicit and shutil.which(binary) is None:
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
