#!/usr/bin/env python3
"""PreInvocation hook that detects /compact checkpoints and re-anchors CEO/Proactive rules."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any


def _resolve_role(conv_id: str, cwd: str, transcript_path: str) -> str | None:
    if cwd:
        sessions_path = Path(cwd) / "hq-sessions.json"
        try:
            sessions = json.loads(sessions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sessions = None
        if isinstance(sessions, dict) and conv_id:
            if sessions.get("proactive") == conv_id:
                return "proactive"
            if sessions.get("ceo") == conv_id:
                return "ceo"

    if transcript_path:
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
                for idx, line in enumerate(fh):
                    if idx >= 40:
                        break
                    if "proactive.md" in line or "PROACTIVE_DIGEST" in line:
                        if "ceo.md" not in line:
                            return "proactive"
                    if "ceo.md" in line or "FACTORY_EVENT" in line:
                        return "ceo"
        except OSError:
            pass
    return None


def _latest_checkpoint_step(transcript_path: str) -> int | None:
    if not transcript_path:
        return None
    latest: int | None = None
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"CHECKPOINT"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("type") == "CHECKPOINT":
                    step_idx = rec.get("step_index")
                    if isinstance(step_idx, int):
                        if latest is None or step_idx > latest:
                            latest = step_idx
    except OSError:
        return None
    return latest


def _read_guard_state(state_path: Path) -> dict[str, int]:
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, int):
            out[k] = v
    return out


def _write_guard_state(state_path: Path, state: dict[str, int]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(state_path)
    except OSError:
        pass


def handle_hook(payload: dict[str, Any], *, prompts_dir: Path | None = None) -> dict[str, Any]:
    if int(payload.get("invocationNum") or 0) != 0:
        return {}
    transcript_path = str(payload.get("transcriptPath") or "")
    checkpoint_step = _latest_checkpoint_step(transcript_path)
    if checkpoint_step is None:
        return {}

    conv_id = str(payload.get("conversationId") or "unknown")
    artifact_dir = str(payload.get("artifactDirectoryPath") or "")
    state_path = Path(artifact_dir) / "scratch" / ".hq_role_guard.json" if artifact_dir else None
    state = _read_guard_state(state_path) if state_path is not None else {}
    last_seen = state.get(conv_id, -1)
    if checkpoint_step <= last_seen:
        return {}

    if state_path is not None:
        state[conv_id] = checkpoint_step
        _write_guard_state(state_path, state)

    cwd = str(payload.get("cwd") or "")
    role = _resolve_role(conv_id, cwd, transcript_path)
    pdir = prompts_dir or Path(os.environ.get("FACTORY_PROMPTS_DIR") or (Path(__file__).resolve().parents[1] / "prompts"))
    if role == "proactive":
        prompt_ref = str(pdir / "proactive.md")
        extra = " Verify candidate beads via research subagents (invoke_subagent) or factory-ctl bead inspect."
    elif role == "ceo":
        prompt_ref = str(pdir / "ceo.md")
        extra = " Delegate large diffs/scrollback to research subagents and act on FACTORY_EVENT packets."
    else:
        prompt_ref = f"{pdir / 'ceo.md'} or {pdir / 'proactive.md'}"
        extra = ""

    msg = (
        f"COMPACTION RECOVERY: Context was compacted (/compact). Immediately re-read {prompt_ref} before taking actions. "
        "Keep every run_command single and prefix-matchable (NO &&, ||, ;, pipes |, sed, python3, or ssh). "
        "Use BypassSandbox: true for factory-ctl, bd, and hc." + extra
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": msg,
                }
            }
        ],
        "terminationBehavior": "",
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = handle_hook(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
