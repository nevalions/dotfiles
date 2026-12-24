#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

DEFAULT_SETTINGS: dict[str, object] = {
    "editorMode": "vim",
    "vimInsertFirst": True,
    "altScreenMode": "always",
}

DEFAULT_KEYBINDINGS: dict[str, list[str]] = {
    "vim.insert.insert_newline": ["alt+enter", "ctrl+j", "shift+enter"],
    "vim.insert.submit": ["ctrl+enter", "ctrl+s", "enter"],
}


def _merge_json_defaults(
    target_path: Path,
    defaults: Mapping[str, object],
    *,
    check: bool = False,
) -> tuple[bool, list[str], str]:
    existed = target_path.exists()
    mode = 0o600
    data: dict[str, object] = {}

    if existed:
        try:
            mode = stat.S_IMODE(target_path.stat().st_mode)
            raw = target_path.read_text(encoding="utf-8")
            loaded = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError) as exc:
            return (False, [], f"Failed to read {target_path}: {exc}")
        if not isinstance(loaded, dict):
            return (False, [], f"Expected JSON object in {target_path}")
        data = dict(loaded)

    changed: list[str] = []
    for key, value in defaults.items():
        if key not in data:
            data[key] = list(value) if isinstance(value, list) else value
            changed.append(key)

    if not changed:
        return (True, [], f"ok: {target_path} already has defaults")
    if check:
        return (True, changed, f"would-set {', '.join(changed)} in {target_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}-",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return (True, changed, f"set {', '.join(changed)} in {target_path}")


def merge_settings(target_home: Path, *, check: bool = False) -> tuple[bool, list[str], str]:
    settings_path = target_home / ".gemini" / "antigravity-cli" / "settings.json"
    return _merge_json_defaults(settings_path, DEFAULT_SETTINGS, check=check)


def merge_keybindings(target_home: Path, *, check: bool = False) -> tuple[bool, list[str], str]:
    keybindings_path = target_home / ".gemini" / "antigravity-cli" / "keybindings.json"
    return _merge_json_defaults(keybindings_path, DEFAULT_KEYBINDINGS, check=check)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Merge tracked non-secret AGY defaults into settings.json and keybindings.json"
    )
    parser.add_argument("--target", type=Path, default=Path.home(), help="Target HOME directory")
    parser.add_argument("--check", action="store_true", help="Dry-run without modifying config files")
    args = parser.parse_args(argv)
    target_home = args.target.expanduser()
    all_ok = True
    for ok, _changed, message in (
        merge_settings(target_home, check=args.check),
        merge_keybindings(target_home, check=args.check),
    ):
        stream = sys.stdout if ok else sys.stderr
        stream.write(message + "\n")
        all_ok = all_ok and ok
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
