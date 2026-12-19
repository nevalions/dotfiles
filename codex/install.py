#!/usr/bin/env python3
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tomllib


def encode(value):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(encode(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(json.dumps(key) + " = " + encode(item) for key, item in value.items()) + " }"
    raise ValueError("Unsupported TOML value type: " + type(value).__name__)


def serialize(data, prefix=()):
    lines = []
    if prefix:
        lines.append("[" + ".".join(json.dumps(part) for part in prefix) + "]")
    for key, value in data.items():
        if not isinstance(value, dict):
            lines.append(json.dumps(key) + " = " + encode(value))
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(serialize(value, (*prefix, key)))
    return "\n".join(lines) + "\n"


def merge(defaults, current):
    result = defaults.copy()
    for key, value in current.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def independent_honcho(current, target):
    servers = current.get("mcp_servers")
    if not isinstance(servers, dict):
        return False
    old = servers.get("honcho")
    if not isinstance(old, dict) or not old:
        return False
    launcher = target / ".local/bin/codex-honcho-mcp"
    return old.get("command") not in ("codex-honcho-mcp", str(launcher))


def backup_config(path, directory, name):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = directory / (name + "." + stamp)
    with path.open("rb") as source:
        with open(backup, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as destination:
            shutil.copyfileobj(source, destination)
    return backup


def prune_empty_directories(path):
    if path.is_symlink() or not path.is_dir():
        return
    for child in path.iterdir():
        prune_empty_directories(child)
    try:
        path.rmdir()
    except OSError:
        pass


def validate_agents_directory(path, source):
    if path.is_symlink():
        if path.resolve() != source.resolve():
            raise ValueError("Existing agents directory is managed by a different symlink: " + str(path))
        return
    if not path.exists():
        return
    if not path.is_dir():
        raise ValueError("Existing agents path is not a directory: " + str(path))
    for child in path.iterdir():
        expected = source / child.name
        if not child.is_symlink() or not expected.is_file() or child.resolve() != expected.resolve():
            raise ValueError("Resolve the local agent conflict before installing; preserved: " + str(child))


def main():
    parser = argparse.ArgumentParser(description="Merge Codex defaults and stow the Codex packages.")
    parser.add_argument("--target", type=Path, default=Path.home())
    parser.add_argument("--check", action="store_true", help="Check config and Stow conflicts without applying.")
    parser.add_argument("--skip-plugins", action="store_true", help="Install config and skills without bundled plugins.")
    parser.add_argument("--recover-generated-config", action="store_true", help="Back up a stale generated config and regenerate it from the target's existing regular config.")
    args = parser.parse_args()
    package = Path(__file__).resolve().parent
    repo = package.parent
    target = args.target.expanduser().resolve()
    if os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]).resolve() != target / ".codex":
        parser.error("This Stow package uses ~/.codex; unset CODEX_HOME or select its parent with --target.")
    agents = target / ".codex/agents"
    try:
        validate_agents_directory(agents, package / ".codex/agents")
    except ValueError as error:
        parser.error(str(error))
    live = target / ".codex/config.toml"
    source = package / ".codex/config.toml"
    defaults = tomllib.loads((package / "config.base.toml").read_text())
    defaults.setdefault("skills", {})["config"] = [
        {"name": "beads", "enabled": False},
        {"path": str(target / ".agents/skills/beads/SKILL.md"), "enabled": True},
    ]
    current = tomllib.loads(live.read_text()) if live.exists() else {}
    merged = merge(defaults, current)
    skip_honcho = independent_honcho(current, target)
    if skip_honcho:
        merged["mcp_servers"]["honcho"] = current["mcp_servers"]["honcho"]
    output = serialize(merged)
    tomllib.loads(output)
    stow_base = ["stow", "--dir", str(repo), "--target", str(target)]
    stow = [*stow_base, "--no-folding", "codex"]
    agents_source = package / ".codex/agents"
    managed_agents_link = agents.is_symlink() and agents.resolve() == agents_source.resolve()
    stow_check = [*stow_base, "--no-folding", "--ignore", r"^\.codex/agents(?:/|$)", "codex"] if managed_agents_link else stow
    agents_stow = [*stow_base, "--ignore", r"^(?!\.codex(?:$|/agents(?:$|/)))"]
    skills_stow = [*stow_base, "codex-skills"]
    if live.is_symlink() and live.resolve() != source.resolve():
        parser.error("Existing config.toml is managed by a different symlink; resolve it before installing.")
    recover_generated = False
    if source.exists() and (not live.is_symlink() or live.resolve() != source.resolve()):
        if source.read_text() != output:
            if not args.recover_generated_config:
                parser.error("Generated config belongs to another target or is stale; use a separate dotfiles checkout for another target. For this target, use --recover-generated-config to back up the generated config and regenerate it from the existing regular live config.")
            if not live.is_file() or live.is_symlink():
                parser.error("--recover-generated-config requires an existing regular live config.toml; preserved the generated config.")
            recover_generated = True
    if skip_honcho:
        print("honcho: independently managed server preserved (skipping stdio shim)")
    else:
        subprocess.run([os.sys.executable, str(package / 'honcho/install.py'), '--target', str(target), '--check'], check=True)
    if args.check:
        result = subprocess.run([*stow_check, "--simulate"], capture_output=True, text=True)
        skills_result = subprocess.run([*skills_stow, "--simulate"], capture_output=True, text=True)
        print("TOML is valid. Existing settings will be preserved.")
        if result.returncode and live.is_file() and not live.is_symlink():
            print("Stow may report the expected config.toml conflict; inspect other conflicts below.")
        print(result.stdout + result.stderr, end="")
        print(skills_result.stdout + skills_result.stderr, end="")
        raise SystemExit(result.returncode or skills_result.returncode)
    backup = None
    generated_backup = None
    directory = target / ".codex/backups"
    if recover_generated:
        generated_backup = backup_config(source, directory, "config.generated.toml")
    if live.is_file() and not live.is_symlink():
        backup = backup_config(live, directory, "config.toml")
    source.parent.mkdir(parents=True, exist_ok=True)
    temporary = source.with_suffix(".toml.tmp")
    with open(temporary, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
        handle.write(output)
    temporary.replace(source)
    if backup:
        live.unlink()
    try:
        subprocess.run([*stow_check, "--simulate"], check=True)
        subprocess.run([*skills_stow, "--simulate"], check=True)
        if managed_agents_link:
            if not agents.is_symlink() or agents.resolve() != agents_source.resolve():
                raise ValueError("Agents directory changed during installation; preserved: " + str(agents))
            agents.unlink()
        subprocess.run(stow, check=True)
        subprocess.run([*agents_stow, "--delete", "codex"], check=True)
        prune_empty_directories(agents)
        subprocess.run([*agents_stow, "codex"], check=True)
        subprocess.run([*stow_base, "--delete", "codex-skills"], check=True)
        prune_empty_directories(target / ".agents/skills")
        subprocess.run(skills_stow, check=True)
    except (subprocess.CalledProcessError, ValueError):
        if backup and not live.exists():
            shutil.copy2(backup, live)
        raise
    if not skip_honcho:
        subprocess.run([os.sys.executable, str(package / 'honcho/install.py'), '--target', str(target)], check=True)
    print("Installed Codex config, agents and skills. Restart Codex to load MCP connections.")
    if backup:
        print("Previous config: " + str(backup))
    if generated_backup:
        print("Previous generated config: " + str(generated_backup))
    if not args.skip_plugins:
        codex = shutil.which("codex")
        if not codex:
            raise SystemExit("Config installed; install Codex and re-run to enable bundled plugins.")
        env = os.environ.copy()
        env["CODEX_HOME"] = str(target / ".codex")
        subprocess.run([codex, "plugin", "marketplace", "add", str(package / "plugin-marketplace")], env=env, check=True)
        for name in ("superpowers", "frontend-design"):
            subprocess.run([codex, "plugin", "add", name + "@dotfiles"], env=env, check=True)


if __name__ == "__main__":
    main()
