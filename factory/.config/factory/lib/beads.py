"""Beads (`bd`) listing, creation, and interactive selection helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Iterable


EXCLUDED_STATUSES: frozenset[str] = frozenset({"closed", "tombstone"})


def _invert_timestamp(ts: str) -> str:
    if not ts:
        return "\uffff"
    raw = ts.strip()
    if not raw:
        return "\uffff"
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        target = raw
    else:
        if dt.tzinfo is not None:
            target = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        else:
            target = raw
    return "".join(chr(0xFFFE - min(ord(ch), 0xFFFE)) for ch in target) + "\uffff"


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
    repo: str = ""
    repo_path: str = ""
    machine: str = ""

    def sort_key(self) -> tuple[str, int, str]:
        """Sort newest created first (falling back to updated), then priority ascending, then id ascending."""
        return (_invert_timestamp(self.created_at or self.updated_at), self.priority, self.id)


@dataclass(frozen=True)
class BeadDetail:
    """Full issue detail record returned by `bd show <id> --json`."""

    id: str
    title: str
    status: str
    priority: int = 2
    issue_type: str = "task"
    owner: str = ""
    assignee: str = ""
    created_at: str = ""
    updated_at: str = ""
    created_by: str = ""
    description: str = ""
    notes: str = ""
    design: str = ""
    acceptance_criteria: str = ""
    labels: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    dependents: tuple[str, ...] = ()
    dependency_count: int = 0
    dependent_count: int = 0
    comment_count: int = 0
    repo: str = ""
    repo_path: str = ""
    machine: str = ""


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


def _extract_issue_list(parsed: Any) -> list[dict[str, Any]]:
    """Extract issue dicts from a bare JSON list or a `{"issues": [...]}` envelope."""
    items: Any = None
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("issues"), list):
        items = parsed["issues"]
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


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
    repo: str = "",
    repo_path: str = "",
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
        repo=repo,
        repo_path=repo_path,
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
        for item in _extract_issue_list(parsed):
            if not item.get("id"):
                continue
            issue = _issue_from_dict(item, default_status=status)
            existing = by_id.get(issue.id)
            if existing is None or issue.sort_key() < existing.sort_key():
                by_id[issue.id] = issue

    return sorted(by_id.values(), key=lambda issue: issue.sort_key())


def _resolve_bead_repo(candidate: Path) -> Path | None:
    try:
        resolved = candidate.expanduser().resolve()
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    beads_dir = resolved / ".beads"
    if not beads_dir.is_dir():
        return None
    if (resolved / ".git").is_file():
        return None
    if (beads_dir / "redirect").is_file():
        return None
    return resolved


def discover_local_bead_repos(
    home: Path | None = None,
    *,
    extra_repos: Iterable[str | Path] = (),
) -> list[Path]:
    """Discover local git repositories with a non-redirected `.beads` directory."""
    base_home = Path(home).expanduser() if home is not None else Path.home()
    candidates: list[Path] = [base_home / "dotfiles", base_home / "ansible"]
    code_dir = base_home / "code"
    if code_dir.is_dir():
        try:
            code_children = sorted(
                (child for child in code_dir.iterdir() if child.is_dir() and not child.name.startswith(".")),
                key=lambda p: p.name,
            )
        except OSError:
            code_children = []
        candidates.extend(code_children)
    extra_paths = sorted((Path(repo).expanduser() for repo in extra_repos), key=lambda p: str(p))
    candidates.extend(extra_paths)

    discovered: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = _resolve_bead_repo(candidate)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        discovered.append(resolved)
    return discovered


def list_open_beads(
    repo_root: str | Path,
    *,
    limit: int = 0,
    timeout: float = 10.0,
) -> tuple[list[BeadIssue], str | None]:
    """List all non-closed beads for `repo_root`, returning `(issues, error_or_none)`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)

    try:
        proc = subprocess.run(
            ["bd", "list", "--brief", "--skip-labels", "--limit", str(limit), "--json"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ([], str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd list exited with code {proc.returncode}").strip()
        return ([], err)

    parsed = _extract_json(proc.stdout)
    if parsed is None:
        if proc.stdout.strip():
            return ([], "malformed JSON from bd list")
        return ([], None)

    if not isinstance(parsed, (list, dict)) or (
        isinstance(parsed, dict) and parsed.get("issues") is not None and not isinstance(parsed.get("issues"), list)
    ):
        return ([], "unexpected JSON payload from bd list")

    issues: list[BeadIssue] = []
    for item in _extract_issue_list(parsed):
        if not item.get("id"):
            continue
        issue = _issue_from_dict(item, repo=repo_name, repo_path=repo_path)
        if issue.status.strip().lower() in EXCLUDED_STATUSES:
            continue
        issues.append(issue)

    return (issues, None)


def list_labeled_ready_beads(
    repo_root: str | Path,
    label: str,
    *,
    timeout: float = 10.0,
) -> list[BeadIssue]:
    """Query open/ready beads in `repo_root` carrying `label`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)
    try:
        proc = subprocess.run(
            ["bd", "ready", "--label", label, "--limit", "20", "--json"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    parsed = _extract_json(proc.stdout)
    issues: list[BeadIssue] = []
    for item in _extract_issue_list(parsed):
        if not item.get("id"):
            continue
        issues.append(_issue_from_dict(item, repo=repo_name, repo_path=repo_path))
    return issues


def _parse_int(raw_val: Any, default: int = 0) -> int:
    if raw_val is None:
        return default
    try:
        return int(raw_val)
    except (TypeError, ValueError):
        return default


def _normalize_labels(raw_labels: Any) -> tuple[str, ...]:
    if not isinstance(raw_labels, list):
        return ()
    result: list[str] = []
    for item in raw_labels:
        if isinstance(item, str):
            val = item.strip()
            if val:
                result.append(val)
        elif isinstance(item, dict):
            val = str(item.get("name") or item.get("label") or item.get("id") or "").strip()
            if val:
                result.append(val)
    return tuple(result)


def _format_dep_item(item: Any, *, prefix: str = "") -> str:
    if isinstance(item, str):
        val = item.strip()
        if not val:
            return ""
        return f"{prefix}: {val}" if prefix else val
    if isinstance(item, dict):
        dep_id = str(item.get("id") or item.get("issue_id") or item.get("target") or "").strip()
        dep_title = str(item.get("title") or "").strip()
        dep_type = str(item.get("type") or item.get("dependency_type") or prefix or "").strip()
        dep_status = str(item.get("status") or "").strip()
        if not dep_id and not dep_title:
            return ""
        head = f"{dep_type}: {dep_id}" if dep_type and dep_id else (dep_id or dep_type)
        if dep_status:
            head = f"{head} [{dep_status}]"
        if dep_title:
            return f"{head} - {dep_title}" if head else dep_title
        return head
    return ""


def _normalize_dep_tuple(raw: dict[str, Any], keys: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    items: list[str] = []
    seen: set[str] = set()
    for field_name, prefix in keys:
        val = raw.get(field_name)
        if not isinstance(val, list):
            continue
        for entry in val:
            formatted = _format_dep_item(entry, prefix=prefix)
            if formatted and formatted not in seen:
                seen.add(formatted)
                items.append(formatted)
    return tuple(items)


def _extract_single_issue_dict(parsed: Any) -> dict[str, Any] | None:
    if isinstance(parsed, dict):
        if isinstance(parsed.get("issues"), list):
            for item in parsed["issues"]:
                if isinstance(item, dict) and item.get("id"):
                    return item
            return None
        if isinstance(parsed.get("issue"), dict):
            return parsed["issue"]
        return parsed if parsed.get("id") else None
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and item.get("id"):
                return item
    return None


def get_bead_detail(
    repo_root: str | Path,
    issue_id: str,
    *,
    timeout: float = 10.0,
) -> tuple[BeadDetail | None, str | None]:
    """Fetch full details for `issue_id` via `bd show <issue_id> --json`."""
    clean_id = str(issue_id or "").strip()
    if not clean_id:
        return (None, "missing issue_id")

    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)

    try:
        proc = subprocess.run(
            ["bd", "show", clean_id, "--json"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (None, str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd show exited with code {proc.returncode}").strip()
        return (None, err)

    parsed = _extract_json(proc.stdout)
    if parsed is None:
        if proc.stdout.strip():
            return (None, "malformed JSON from bd show")
        return (None, "empty output from bd show")

    raw = _extract_single_issue_dict(parsed)
    if raw is None:
        return (None, f"issue {clean_id} not found in bd show output")

    dependencies = _normalize_dep_tuple(
        raw,
        (("dependencies", ""), ("blocked_by", "blocked_by"), ("blocks", "blocks")),
    )
    dependents = _normalize_dep_tuple(raw, (("dependents", ""),))
    dep_count = _parse_int(raw.get("dependency_count"), len(dependencies))
    dept_count = _parse_int(raw.get("dependent_count"), len(dependents))

    detail = BeadDetail(
        id=str(raw.get("id") or clean_id),
        title=str(raw.get("title") or ""),
        status=str(raw.get("status") or ""),
        priority=_parse_priority(raw.get("priority"), 2),
        issue_type=str(raw.get("issue_type") or "task"),
        owner=str(raw.get("owner") or ""),
        assignee=str(raw.get("assignee") or ""),
        created_at=str(raw.get("created_at") or ""),
        updated_at=str(raw.get("updated_at") or ""),
        created_by=str(raw.get("created_by") or ""),
        description=str(raw.get("description") or ""),
        notes=str(raw.get("notes") or ""),
        design=str(raw.get("design") or ""),
        acceptance_criteria=str(raw.get("acceptance_criteria") or ""),
        labels=_normalize_labels(raw.get("labels")),
        dependencies=dependencies,
        dependents=dependents,
        dependency_count=dep_count,
        dependent_count=dept_count,
        comment_count=_parse_int(raw.get("comment_count"), 0),
        repo=repo_name,
        repo_path=repo_path,
    )
    return (detail, None)


def collect_local_beads(
    repos: Iterable[str | Path],
    *,
    max_workers: int = 8,
    limit_per_repo: int = 0,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Concurrently collect and globally sort all non-closed beads across `repos`."""
    unique_repos: list[Path] = []
    seen_repos: set[Path] = set()
    for repo in repos:
        raw_path = Path(repo).expanduser()
        try:
            resolved = raw_path.resolve()
        except OSError:
            resolved = raw_path
        if resolved in seen_repos:
            continue
        seen_repos.add(resolved)
        unique_repos.append(resolved)

    errors: dict[str, str] = {}
    by_key: dict[tuple[str, str], BeadIssue] = {}
    if unique_repos:
        workers = max(1, min(max_workers, len(unique_repos)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                (repo_path, pool.submit(list_open_beads, repo_path, limit=limit_per_repo, timeout=timeout))
                for repo_path in unique_repos
            ]
            for repo_path, future in futures:
                try:
                    repo_issues, err = future.result()
                except Exception as exc:
                    errors[repo_path.name or str(repo_path)] = str(exc)
                    continue
                if err:
                    errors[repo_path.name or str(repo_path)] = err
                for issue in repo_issues:
                    if issue.status.strip().lower() in EXCLUDED_STATUSES:
                        continue
                    dedup_key = (issue.repo_path or str(repo_path), issue.id)
                    existing = by_key.get(dedup_key)
                    if existing is None or issue.sort_key() < existing.sort_key():
                        by_key[dedup_key] = issue

    sorted_issues = sorted(by_key.values(), key=lambda issue: (*issue.sort_key(), issue.repo))
    status_counts: dict[str, int] = {}
    repos_with_beads: set[str] = set()
    for issue in sorted_issues:
        status_key = issue.status.strip().lower() or "unknown"
        status_counts[status_key] = status_counts.get(status_key, 0) + 1
        repos_with_beads.add(issue.repo_path or issue.repo)

    return {
        "repos_scanned": len(unique_repos),
        "repos_with_beads": len(repos_with_beads),
        "repo_paths": [str(p) for p in unique_repos],
        "issues": sorted_issues,
        "status_counts": status_counts,
        "errors": errors,
    }


def format_iso_timestamp(ts: str, *, tz: tzinfo | None = None, compact: bool = False) -> str:
    """Format an ISO-8601/RFC3339 timestamp as `YYYY-MM-DD HH:MM` or compact `MM-DD HH:MM`."""
    raw = (ts or "").strip()
    if not raw:
        return "-"
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return (raw[:11] if compact else raw[:16]) or "-"
    if dt.tzinfo is None:
        if tz is not None:
            dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz) if tz is not None else dt.astimezone()
    return dt.strftime("%m-%d %H:%M" if compact else "%Y-%m-%d %H:%M")


def format_updated_date(ts: str, *, tz: tzinfo | None = None) -> str:
    """Format an ISO-8601/RFC3339 timestamp as `YYYY-MM-DD HH:MM` in local time or `tz`."""
    return format_iso_timestamp(ts, tz=tz, compact=False)


def format_epoch_timestamp(ts: float | int | None, *, tz: tzinfo | None = None, compact: bool = False) -> str:
    """Format a Unix epoch timestamp as `YYYY-MM-DD HH:MM` or compact `MM-DD HH:MM`."""
    if ts is None or isinstance(ts, bool):
        return "-"
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return "-"
    if value <= 0 or value != value:
        return "-"
    try:
        dt = datetime.fromtimestamp(value, tz=tz)
    except (OSError, OverflowError, ValueError):
        return "-"
    return dt.strftime("%m-%d %H:%M" if compact else "%Y-%m-%d %H:%M")


def _clamp_line(line: str, max_width: int) -> str:
    if len(line) <= max_width:
        return line
    if max_width <= 3:
        return line[:max_width]
    return line[: max_width - 3] + "..."


def render_beads_board(
    snapshot: dict[str, Any],
    *,
    max_rows: int | None = None,
    width: int | None = None,
    tz: tzinfo | None = None,
    refreshed_at: datetime | None = None,
) -> str:
    """Render a plain-ASCII table of open beads across local repositories."""
    issues: list[BeadIssue] = sorted(
        snapshot.get("issues") or [],
        key=lambda issue: (*issue.sort_key(), issue.repo),
    )
    repos_scanned = int(snapshot.get("repos_scanned") or 0)
    repos_with_beads = int(snapshot.get("repos_with_beads") or 0)
    status_counts: dict[str, int] = dict(snapshot.get("status_counts") or {})
    errors: dict[str, str] = dict(snapshot.get("errors") or {})

    if refreshed_at is None:
        now_dt = datetime.now(tz) if tz is not None else datetime.now()
    elif tz is not None and refreshed_at.tzinfo is not None:
        now_dt = refreshed_at.astimezone(tz)
    else:
        now_dt = refreshed_at

    breakdown = ", ".join(f"{k}:{v}" for k, v in sorted(status_counts.items())) if status_counts else "none"
    term_width = max(1, width if width is not None else shutil.get_terminal_size((120, 40)).columns)

    lines = [
        _clamp_line(
            f"Beads Tracker (localhost)  |  Open: {len(issues)} across {repos_with_beads}/{repos_scanned} repos  |  {breakdown}  |  Refreshed {now_dt.strftime('%H:%M:%S')}",
            term_width,
        ),
    ]
    if errors:
        err_summary = "; ".join(f"{repo}: {msg.splitlines()[0]}" for repo, msg in sorted(errors.items()))
        lines.append(_clamp_line(f"Errors ({len(errors)}): {err_summary}", term_width))

    if term_width >= 105:
        title_width = max(24, term_width - 81)
        lines.append(
            _clamp_line(
                f"{'REPO':<14} {'ID':<16} {'STATUS':<11} {'P':<2} {'CREATED':<16} {'UPDATED':<16} TITLE",
                term_width,
            )
        )
        lines.append("-" * min(term_width, 81 + title_width))
    elif term_width >= 72:
        title_width = max(12, term_width - 55)
        lines.append(
            _clamp_line(
                f"{'REPO':<12} {'ID':<14} {'STATUS':<11} {'P':<2} {'CREATED':<11} TITLE",
                term_width,
            )
        )
        lines.append("-" * min(term_width, 55 + title_width))
    else:
        title_width = max(8, term_width - 18)
        lines.append(_clamp_line(f"{'ID':<14} {'P':<2} TITLE", term_width))
        lines.append("-" * min(term_width, 18 + title_width))

    visible_issues = issues[:max_rows] if (max_rows is not None and max_rows > 0) else issues
    for issue in visible_issues:
        title_col = issue.title.replace("\r", " ").replace("\n", " ")[:title_width]
        prio_col = f"P{issue.priority}"[:2]
        if term_width >= 105:
            repo_col = (issue.repo or "-")[:14]
            id_col = (issue.id or "-")[:16]
            status_col = (issue.status or "-")[:11]
            created_col = format_iso_timestamp(issue.created_at, tz=tz, compact=False)[:16]
            updated_col = format_iso_timestamp(issue.updated_at, tz=tz, compact=False)[:16]
            row = f"{repo_col:<14} {id_col:<16} {status_col:<11} {prio_col:<2} {created_col:<16} {updated_col:<16} {title_col}"
        elif term_width >= 72:
            repo_col = (issue.repo or "-")[:12]
            id_col = (issue.id or "-")[:14]
            status_col = (issue.status or "-")[:11]
            created_col = format_iso_timestamp(issue.created_at, tz=tz, compact=True)[:11]
            row = f"{repo_col:<12} {id_col:<14} {status_col:<11} {prio_col:<2} {created_col:<11} {title_col}"
        else:
            id_col = (issue.id or "-")[:14]
            row = f"{id_col:<14} {prio_col:<2} {title_col}"
        lines.append(_clamp_line(row, term_width))

    if not issues:
        lines.append(_clamp_line("(no open beads found)", term_width))
    elif max_rows is not None and max_rows > 0 and len(issues) > max_rows:
        remaining = len(issues) - max_rows
        lines.append(_clamp_line(f"... +{remaining} more (use --limit 0 to show all)", term_width))

    return "\n".join(lines)


def create_bead(
    repo_root: str | Path,
    title: str,
    *,
    description: str = "",
    priority: int = 2,
    issue_type: str = "task",
    acceptance: str = "",
    labels: Iterable[str] = (),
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
    for lbl in labels:
        cleaned = str(lbl or "").strip()
        if cleaned:
            cmd.extend(["-l", cleaned])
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
