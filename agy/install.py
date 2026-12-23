#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

DEFAULT_SETTINGS: dict[str, object] = {
    "editorMode": "vim",
    "altScreenMode": "always",
}


def merge_settings(target_home: Path, *, check: bool = False) -> tuple[bool, list[str], str]:
    settings_path = target_home / ".gemini" / "antigravity-cli" / "settings.json"
    existed = settings_path.exists()
    mode = 0o600
    data: dict[str, object] = {}

    if existed:
        try:
            mode = stat.S_IMODE(settings_path.stat().st_mode)
            raw = settings_path.read_text(encoding="utf-8")
            loaded = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError) as exc:
            return (False, [], f"Failed to read {settings_path}: {exc}")
        if not isinstance(loaded, dict):
            return (False, [], f"Expected JSON object in {settings_path}")
        data = dict(loaded)

    changed: list[str] = []
    for key, value in DEFAULT_SETTINGS.items():
        if key not in data:
            data[key] = value
            changed.append(key)

    if not changed:
        return (True, [], f"ok: {settings_path} already has defaults")
    if check:
        return (True, changed, f"would-set {', '.join(changed)} in {settings_path}")

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(settings_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, settings_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return (True, changed, f"set {', '.join(changed)} in {settings_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Merge tracked non-secret AGY defaults into settings.json")
    parser.add_argument("--target", type=Path, default=Path.home(), help="Target HOME directory")
    parser.add_argument("--check", action="store_true", help="Dry-run without modifying settings.json")
    args = parser.parse_args(argv)
    ok, _changed, message = merge_settings(args.target.expanduser(), check=args.check)
    stream = sys.stdout if ok else sys.stderr
    stream.write(message + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
