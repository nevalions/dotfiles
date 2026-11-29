"""Beads (`bd`) listing, creation, and interactive selection helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any


def _invert_timestamp(ts: str) -> str:
    if not ts:
        return "\uffff"
    return "".join(chr(0xFFFE - min(ord(ch), 0xFFFE)) for ch in ts) + "\uffff"


@dataclass(frozen=True)
class BeadIssue:
    """Normalized issue record returned by `bd --json`."""

    id: str
    title: str
    status: str
    priority: int = 2
    updated_at: str = ""
    created_at: str = ""
    description: str = ""
    issue_type: str = "task"
    assignee: str = ""

    def sort_key(self) -> tuple[str, int, str]:
        """Sort most recently worked first, then priority ascending, then id ascending."""
        return (_invert_timestamp(self.updated_at or self.created_at), self.priority, self.id)


def _extract_json(stdout: str) -> Any:
    """Parse the first valid JSON value from `bd --json` output, ignoring leading warnings or trailing notes."""
    if not stdout or not stdout.strip():
        return None
    decoder = json.JSONDecoder()
    idx = 0
    length = len(stdout)
    while idx < length:
        next_obj = stdout.find("{", idx)
        next_arr = stdout.find("[", idx)
        candidates = [pos for pos in (next_obj, next_arr) if pos != -1]
        if not candidates:
            return None
        start = min(candidates)
        try:
            value, _ = decoder.raw_decode(stdout, start)
            return value
        except json.JSONDecodeError:
            idx = start + 1
    return None


def _parse_priority(raw_priority: Any, default: int = 2) -> int:
    if raw_priority is None:
        return default
    try:
        return int(raw_priority)
    except (TypeError, ValueError):
        return default


def _issue_from_dict(
    raw: dict[str, Any],
    *,
    default_title: str = "",
    default_status: str = "",
    default_priority: int = 2,
    default_description: str = "",
    default_issue_type: str = "task",
) -> BeadIssue:
    return BeadIssue(
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or default_title),
        status=str(raw.get("status") or default_status),
        priority=_parse_priority(raw.get("priority"), default_priority),
        updated_at=str(raw.get("updated_at") or ""),
        created_at=str(raw.get("created_at") or ""),
        description=str(raw.get("description") or default_description),
        issue_type=str(raw.get("issue_type") or default_issue_type),
        assignee=str(raw.get("assignee") or ""),
    )


def list_beads(
    repo_root: str | Path,
    *,
    statuses: tuple[str, ...] = ("in_progress", "open", "blocked"),
    limit: int = 50,
) -> list[BeadIssue]:
    """List deduplicated beads across `statuses`, ordered most-recently-worked first."""
    by_id: dict[str, BeadIssue] = {}
    cwd = str(repo_root)

    for status in statuses:
        try:
            proc = subprocess.run(
                ["bd", "list", "--status", status, "--limit", str(limit), "--json"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except OSError:
            return []
        except subprocess.TimeoutExpired:
            continue

        if proc.returncode != 0:
            continue

        parsed = _extract_json(proc.stdout)
        if not isinstance(parsed, list):
            continue

        for item in parsed:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            issue = _issue_from_dict(item, default_status=status)
            existing = by_id.get(issue.id)
            if existing is None or issue.sort_key() < existing.sort_key():
                by_id[issue.id] = issue

    return sorted(by_id.values(), key=lambda issue: issue.sort_key())


def create_bead(
    repo_root: str | Path,
    title: str,
    *,
    description: str = "",
    priority: int = 2,
    issue_type: str = "task",
    acceptance: str = "",
    actor: str | None = None,
) -> BeadIssue:
    """Create a new bead via `bd create --json` and return the created `BeadIssue`."""
    cmd: list[str] = ["bd"]
    if actor:
        cmd.extend(["--actor", actor])
    cmd.extend(["create", title, "-t", issue_type, "-p", str(priority)])
    if description:
        cmd.extend(["-d", description])
    if acceptance:
        cmd.extend(["--acceptance", acceptance])
    cmd.append("--json")

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"bd create failed: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd create exited with code {proc.returncode}").strip()
        raise RuntimeError(err)

    parsed = _extract_json(proc.stdout)
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        parsed = parsed[0]

    if not isinstance(parsed, dict) or not parsed.get("id"):
        err = (proc.stderr or proc.stdout or "bd create did not return a JSON object with id").strip()
        raise RuntimeError(err)

    return _issue_from_dict(
        parsed,
        default_title=title,
        default_status="open",
        default_priority=priority,
        default_description=description,
        default_issue_type=issue_type,
    )


def pick_item(
    items: list[tuple[str, str]],
    *,
    prompt: str = "Select> ",
    header: str = "",
    use_fzf: bool = True,
) -> str | None:
    """Interactively pick a `(key, label)` item via fzf when available, else a numbered menu."""
    if not items:
        return None

    fzf_bin = shutil.which("fzf") if use_fzf else None
    if fzf_bin and sys.stdin.isatty() and sys.stdout.isatty():
        cmd = [
            fzf_bin,
            "--height=50%",
            "--reverse",
            "--delimiter=\t",
            "--with-nth=2..",
            f"--prompt={prompt}",
            "--no-sort",
        ]
        if header:
            cmd.append(f"--header={header}")

        payload_lines = [
            f"{key}\t{label.replace(chr(13), ' ').replace(chr(10), ' ')}"
            for key, label in items
        ]
        try:
            proc = subprocess.run(
                cmd,
                input="\n".join(payload_lines) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                check=False,
            )
        except OSError:
            proc = None

        if proc is not None:
            if proc.returncode != 0:
                return None
            selected = proc.stdout.splitlines()[0] if proc.stdout.strip() else ""
            if not selected:
                return None
            key = selected.split("\t", 1)[0]
            return key or None

    if header:
        print(header)
    for idx, (_, label) in enumerate(items):
        print(f"{idx}) {label}")

    try:
        choice = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return None

    if not choice or choice.lower() == "q":
        return None

    if choice.isdigit():
        idx = int(choice)
        if 0 <= idx < len(items):
            return items[idx][0]

    for key, _ in items:
        if choice == key:
            return key

    return None
