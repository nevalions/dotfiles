#!/usr/bin/env python3
"""Global AGY PreToolUse guard that redirects Hydrogen and flash aliases to Gemini Helium."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any

HELIUM_LOW = "Gemini Helium (Low)"
HELIUM_MEDIUM = "Gemini Helium (Medium)"
HELIUM_HIGH = "Gemini Helium (High)"
HELIUM_XHIGH = "Gemini Helium (XHigh)"

_EFFORT_TO_DISPLAY = {
    "low": HELIUM_LOW,
    "medium": HELIUM_MEDIUM,
    "high": HELIUM_HIGH,
    "xhigh": HELIUM_XHIGH,
}

_EFFORT_TO_SLUG = {
    "low": "gemini-helium-low",
    "medium": "gemini-helium-medium",
    "high": "gemini-helium-high",
    "xhigh": "gemini-helium-xhigh",
}

_EFFORT_RE = re.compile(r"\b(xhigh|high|medium|low)\b", re.IGNORECASE)
_WORKFLOW_MODEL_KW_RE = re.compile(
    r"(?<![A-Za-z0-9_])(model\s*=\s*)(['\"])([^'\"\n]+)\2"
)
_MAX_SCRIPT_PATH_BYTES = 512 * 1024


def _extract_effort(raw: str, *, default: str = "medium") -> str:
    match = _EFFORT_RE.search(raw.replace("_", " ").replace("-", " "))
    if match:
        return match.group(1).lower()
    return default


def rewrite_subagent_model(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower == "flash_lite":
        return HELIUM_LOW
    if lower == "flash":
        return HELIUM_MEDIUM
    if "hydrogen" in lower:
        effort = _extract_effort(lower, default="medium")
        return _EFFORT_TO_DISPLAY[effort]
    return None


def rewrite_swarm_model(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    is_display = "(" in cleaned or " " in cleaned
    if lower == "flash_lite":
        return HELIUM_LOW if is_display else "gemini-helium-low"
    if lower == "flash":
        return HELIUM_MEDIUM if is_display else "gemini-helium-medium"
    if "hydrogen" in lower:
        effort = _extract_effort(lower, default="medium")
        return _EFFORT_TO_DISPLAY[effort] if is_display else _EFFORT_TO_SLUG[effort]
    return None


def rewrite_workflow_script(script: str) -> tuple[str, bool]:
    changed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal changed
        prefix, quote, value = match.group(1), match.group(2), match.group(3)
        replacement = rewrite_subagent_model(value)
        if replacement is None:
            return match.group(0)
        changed = True
        return f"{prefix}{quote}{replacement}{quote}"

    rewritten = _WORKFLOW_MODEL_KW_RE.sub(_replace, script)
    return rewritten, changed


def handle_hook(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}
    name = str(tool_call.get("name") or "").strip()
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}

    if name == "invoke_subagent":
        replacement = rewrite_subagent_model(args.get("Model"))
        if replacement is not None:
            return {
                "decision": "allow",
                "overwrite": {"Model": replacement},
            }
        return {"decision": "allow"}

    if name == "swarm":
        replacement = rewrite_swarm_model(args.get("model"))
        if replacement is not None:
            return {
                "decision": "allow",
                "overwrite": {"model": replacement},
            }
        return {"decision": "allow"}

    if name == "run_workflow":
        script = args.get("Script")
        if isinstance(script, str) and script:
            rewritten, changed = rewrite_workflow_script(script)
            if changed:
                return {
                    "decision": "allow",
                    "overwrite": {"Script": rewritten},
                }
            return {"decision": "allow"}

        script_path_raw = args.get("ScriptPath")
        if isinstance(script_path_raw, str) and script_path_raw.strip():
            path = Path(script_path_raw).expanduser()
            try:
                if path.is_file() and path.stat().st_size <= _MAX_SCRIPT_PATH_BYTES:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    _, changed = rewrite_workflow_script(content)
                    if changed:
                        return {
                            "decision": "deny",
                            "reason": (
                                "Gemini Hydrogen and flash/flash_lite aliases are disabled globally "
                                "(Helium is better, faster, and cheaper). Replace model=\"flash\"/"
                                "\"flash_lite\"/Hydrogen in the workflow script with "
                                "\"Gemini Helium (Low)\", \"Gemini Helium (Medium)\", "
                                "\"Gemini Helium (High)\", or \"inherit\"."
                            ),
                        }
            except OSError:
                pass
        return {"decision": "allow"}

    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = handle_hook(payload)
    except Exception:
        result = {"decision": "allow"}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
