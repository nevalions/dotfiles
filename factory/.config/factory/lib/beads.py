"""Beads (`bd`) listing, creation, and interactive selection helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, tzinfo
import errno
try:
    import fcntl
except ImportError:
    fcntl = None
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .ssh_mux import ScopedSshMux

DEFAULT_BEADS_SYNC_PACE_S = 0.4
DEFAULT_BEADS_SYNC_PACE_UNMUXED_S = 1.5
_PULL_MERGE_STRIP_RE = re.compile(r"\b(?:no|0)\s+(?:merge(?:s|d)?|conflict(?:s|ed)?)\b", re.IGNORECASE)
_PULL_MERGE_RE = re.compile(r"\b(?:merge(?:d|s|r)?|merging|conflict(?:s|ed)?)\b", re.IGNORECASE)
_VC_UNCOMMITTED_KEYS = (
    "uncommitted",
    "dirty",
    "has_uncommitted",
    "staged",
    "unstaged",
    "untracked",
    "changes",
    "working_set",
    "working_changes",
)
_VC_MERGING_KEYS = (
    "merging",
    "is_merging",
    "merge_in_progress",
    "in_merge",
    "conflicts",
    "merge_conflicts",
)


EXCLUDED_STATUSES: frozenset[str] = frozenset({"closed", "tombstone"})
_EPIC_LABELS: frozenset[str] = frozenset({"epic", "umbrella"})
_EPIC_TITLE_PREFIXES: tuple[str, ...] = ("[epic]", "[umbrella]", "epic:", "umbrella:")


def canonical_repo_name(repo: str, repo_path: str = "", machine: str = "") -> str:
    """Return canonical repository name without `<machine>/` or `<machine>:` prefixes."""
    cleaned_repo = (repo or "").strip()
    cleaned_machine = (machine or "").strip()
    if cleaned_repo:
        if cleaned_machine and cleaned_repo.startswith(f"{cleaned_machine}/"):
            return cleaned_repo[len(cleaned_machine) + 1 :]
        if "/" in cleaned_repo:
            return cleaned_repo.split("/", 1)[1]
        return cleaned_repo

    cleaned_path = (repo_path or "").strip()
    if not cleaned_path:
        return ""
    if cleaned_machine and cleaned_path.startswith(f"{cleaned_machine}:"):
        cleaned_path = cleaned_path[len(cleaned_machine) + 1 :]
    elif ":" in cleaned_path and not cleaned_path.startswith("/"):
        _, _, remainder = cleaned_path.partition(":")
        if remainder.startswith("/") or remainder.startswith("~"):
            cleaned_path = remainder
    return Path(cleaned_path).name or cleaned_path


def parse_iso_timestamp(ts: str) -> float | None:
    """Parse an ISO-8601/RFC3339 timestamp string into UTC epoch seconds, or `None`."""
    raw = (ts or "").strip()
    if not raw:
        return None
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def status_authority_rank(status: str) -> int:
    """Return authority rank: closed/tombstone (3) > non-open (2) > open/ready (1) > empty (0)."""
    norm = (status or "").strip().lower()
    if not norm:
        return 0
    if norm in EXCLUDED_STATUSES:
        return 3
    if norm in ("open", "ready"):
        return 1
    return 2


def is_epic_issue(*, issue_type: str = "", title: str = "", labels: Sequence[str] = ()) -> bool:
    """Return True if an issue is an epic or umbrella issue by type, label, or leading title tag."""
    if (issue_type or "").strip().lower() == "epic":
        return True
    for label in labels:
        if str(label).strip().lower() in _EPIC_LABELS:
            return True
    title_norm = (title or "").lstrip().lower()
    return any(title_norm.startswith(prefix) for prefix in _EPIC_TITLE_PREFIXES)


def _record_timestamp(record: Any) -> float | None:
    ts = parse_iso_timestamp(getattr(record, "updated_at", "") or "")
    if ts is not None:
        return ts
    return parse_iso_timestamp(getattr(record, "created_at", "") or "")


def _record_is_epic(record: Any) -> bool:
    return is_epic_issue(
        issue_type=getattr(record, "issue_type", "") or "",
        title=getattr(record, "title", "") or "",
        labels=getattr(record, "labels", ()) or (),
    )


def choose_authoritative_record(
    existing: Any,
    candidate: Any,
    *,
    preferred_machine: str = "",
    prefer_epic: bool = False,
    prefer_remote: bool = False,
) -> Any:
    """Select the authoritative record between two copies of the same `(canonical_repo, issue_id)`."""
    ts_existing = _record_timestamp(existing)
    ts_candidate = _record_timestamp(candidate)
    if ts_existing is not None and ts_candidate is not None and ts_existing != ts_candidate:
        return candidate if ts_candidate > ts_existing else existing

    rank_existing = status_authority_rank(getattr(existing, "status", ""))
    rank_candidate = status_authority_rank(getattr(candidate, "status", ""))
    if rank_existing != rank_candidate:
        return candidate if rank_candidate > rank_existing else existing

    if (ts_existing is None) != (ts_candidate is None):
        return candidate if ts_candidate is not None else existing

    if prefer_epic:
        epic_existing = _record_is_epic(existing)
        epic_candidate = _record_is_epic(candidate)
        if epic_existing != epic_candidate:
            return candidate if epic_candidate else existing

    pref = (preferred_machine or "").strip()
    if pref:
        pref_existing = (getattr(existing, "machine", "") or "") == pref
        pref_candidate = (getattr(candidate, "machine", "") or "") == pref
        if pref_existing != pref_candidate:
            return candidate if pref_candidate else existing

    local_existing = not (getattr(existing, "machine", "") or "")
    local_candidate = not (getattr(candidate, "machine", "") or "")
    if local_existing != local_candidate:
        if prefer_remote:
            return existing if local_candidate else candidate
        return candidate if local_candidate else existing

    key_existing = (
        getattr(existing, "machine", "") or "",
        getattr(existing, "repo_path", "") or "",
        getattr(existing, "repo", "") or "",
    )
    key_candidate = (
        getattr(candidate, "machine", "") or "",
        getattr(candidate, "repo_path", "") or "",
        getattr(candidate, "repo", "") or "",
    )
    return candidate if key_candidate < key_existing else existing


def _fresher_timestamp(ts_a: str, ts_b: str) -> str:
    parsed_a = parse_iso_timestamp(ts_a)
    parsed_b = parse_iso_timestamp(ts_b)
    if parsed_a is not None and parsed_b is not None:
        return ts_b if parsed_b > parsed_a else ts_a
    if parsed_b is not None:
        return ts_b
    if parsed_a is not None:
        return ts_a
    return ts_b or ts_a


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
    closed_at: str = ""
    close_reason: str = ""
    dependency_count: int = 0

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
    closed_at: str = ""
    close_reason: str = ""


def _extract_json_with_span(stdout: str) -> tuple[Any, int, int] | None:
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
            value, end = decoder.raw_decode(stdout, start)
            return (value, start, end)
        except json.JSONDecodeError:
            idx = start + 1
    return None


def _extract_json(stdout: str) -> Any:
    """Parse the first valid JSON value from `bd --json` output, ignoring leading warnings or trailing notes."""
    found = _extract_json_with_span(stdout)
    return found[0] if found is not None else None


_BD_LOCK_GUARD = threading.Lock()
_BD_LOCK_REFCNT: dict[tuple[int, str], int] = {}
_VALID_CONFLICT_STRATEGIES: frozenset[str] = frozenset({"ours", "theirs"})


def _resolve_bd_lock_dir() -> Path:
    """Resolve a writable advisory lock directory outside any repository `.beads/`."""
    candidates: list[Path] = []
    env_dir = os.environ.get("FACTORY_BEADS_LOCK_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        if xdg_state:
            candidates.append(Path(xdg_state).expanduser() / "factory" / "locks")
        else:
            candidates.append(Path.home() / ".local" / "state" / "factory" / "locks")
    candidates.append(Path(tempfile.gettempdir()) / f"factory-bd-locks-{os.getuid()}")
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            if os.access(candidate, os.W_OK | os.X_OK):
                return candidate
        except OSError:
            continue
    return Path(tempfile.gettempdir())


@contextmanager
def _repo_bd_lock(repo_root: str | Path, *, timeout: float = 15.0) -> Iterator[Path | None]:
    """Acquire a re-entrant per-repo advisory file lock outside `<repo>/.beads/`."""
    raw = Path(repo_root).expanduser()
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = raw
    digest = hashlib.sha1(str(resolved).encode("utf-8", errors="replace")).hexdigest()[:16]
    lock_path = _resolve_bd_lock_dir() / f"bd-{digest}.lock"
    key = (threading.get_ident(), str(lock_path))

    with _BD_LOCK_GUARD:
        depth = _BD_LOCK_REFCNT.get(key, 0)
        if depth > 0:
            _BD_LOCK_REFCNT[key] = depth + 1
            reentered = True
        else:
            reentered = False

    if reentered:
        try:
            yield lock_path
        finally:
            with _BD_LOCK_GUARD:
                cur = _BD_LOCK_REFCNT.get(key, 1)
                if cur <= 1:
                    _BD_LOCK_REFCNT.pop(key, None)
                else:
                    _BD_LOCK_REFCNT[key] = cur - 1
        return

    if fcntl is None:
        with _BD_LOCK_GUARD:
            _BD_LOCK_REFCNT[key] = 1
        try:
            yield None
        finally:
            with _BD_LOCK_GUARD:
                _BD_LOCK_REFCNT.pop(key, None)
        return

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for beads lock {lock_path}") from exc
                time.sleep(min(0.05, max(0.005, remaining)))
        with _BD_LOCK_GUARD:
            _BD_LOCK_REFCNT[key] = 1
        yield lock_path
    finally:
        with _BD_LOCK_GUARD:
            _BD_LOCK_REFCNT.pop(key, None)
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _non_json_stdout_text(stdout: str) -> str:
    if not stdout:
        return ""
    found = _extract_json_with_span(stdout)
    if found is None:
        return stdout
    _, start, end = found
    return f"{stdout[:start]}\n{stdout[end:]}"


_BD_WARN_PREFIX_RE = re.compile(r"^(?:warn(?:\[\d+\]|:|\s)|warning:)", re.IGNORECASE)
_BD_HINT_PREFIX_RE = re.compile(r"^(?:hint:|note:)", re.IGNORECASE)


def extract_bd_warnings(stdout: str, stderr: str) -> list[str]:
    """Extract deduplicated `bd` / `embeddeddolt` warning lines while ignoring JSON bodies and `--json` notes."""
    warnings: list[str] = []
    seen: set[str] = set()
    stdout_non_json = _non_json_stdout_text(stdout or "")
    for stream in (stderr or "", stdout_non_json):
        for raw_line in stream.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            low = line.lower()
            if "note: bd --json output format will change" in low:
                continue
            has_warn_prefix = bool(_BD_WARN_PREFIX_RE.match(line))
            has_structured_marker = (
                "incomplete database directory" in low
                or "workspace gate acquisition failed" in low
                or ("repo_state.json" in low and ("incomplete" in low or "warn" in low or "error" in low))
            )
            if has_warn_prefix or has_structured_marker:
                bounded = line[:400]
                if bounded not in seen:
                    seen.add(bounded)
                    warnings.append(bounded)
                    if len(warnings) >= 20:
                        return warnings
    return warnings


def order_bd_error_lines(raw: str) -> list[str]:
    """Order and deduplicate `bd` error output lines so `Error:` precedes leading `Warning:`/`Hint:` lines."""
    buckets: dict[str, list[str]] = {"error": [], "other": [], "warning": [], "hint": []}
    seen: dict[str, set[str]] = {k: set() for k in buckets}
    current = "other"
    for raw_line in (raw or "").splitlines():
        trimmed = raw_line.strip()
        if not trimmed:
            current = "other"
            continue
        low = trimmed.lower()
        if low.startswith("note: bd --json output format will change"):
            continue
        if not raw_line[:1].isspace():
            if low.startswith("error:"):
                current = "error"
            elif _BD_WARN_PREFIX_RE.match(trimmed):
                current = "warning"
            elif _BD_HINT_PREFIX_RE.match(trimmed):
                current = "hint"
            else:
                current = "other"
        if trimmed not in seen[current]:
            seen[current].add(trimmed)
            buckets[current].append(trimmed)
    return buckets["error"] + buckets["other"] + buckets["warning"] + buckets["hint"]


def summarize_bd_error(raw: str) -> str:
    """Return the primary diagnostic line from `bd` output, preferring `Error:` over `Warning:`/`Hint:`."""
    ordered = order_bd_error_lines(raw)
    return ordered[0] if ordered else ""


def _ensure_beads_dir_mode(beads_dir: Path, *, mode: int = 0o700) -> bool:
    """Tighten a user-owned non-symlink `.beads/` directory to `0700` when needed."""
    try:
        if beads_dir.is_symlink() or not beads_dir.is_dir():
            return False
        st = beads_dir.lstat()
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) == mode:
            return False
        os.chmod(beads_dir, mode)
        return True
    except OSError:
        return False


def _tighten_repo_beads_dirs(
    repo_root: Path,
    actions: list[dict[str, Any]],
    *extra_dirs: Path,
) -> None:
    """Tighten deduplicated repository `.beads/` directories to `0700` and record any changes."""
    for candidate in dict.fromkeys((repo_root / ".beads", *extra_dirs)):
        if _ensure_beads_dir_mode(candidate):
            actions.append({"action": "chmod_0700", "path": str(candidate), "ok": True})


def is_embeddeddolt_conflict_error(text: str) -> bool:
    """Return True when `text` indicates an embedded Dolt Error 1105 merge conflict."""
    low = (text or "").lower()
    return (
        "error 1105" in low
        or "merge conflict detected" in low
        or "@autocommit transaction rolled back" in low
        or "dolt_conflicts" in low
        or "unresolved merge conflict" in low
    )


def classify_bd_error(text: str, *, timed_out: bool = False) -> str:
    """Classify a `bd` error string into a canonical recovery category."""
    low = (text or "").lower()
    if timed_out or "timed out" in low or "timeoutexpired" in low:
        return "timeout"
    if is_embeddeddolt_conflict_error(low):
        return "merge_conflict_1105"
    if "already closed" in low:
        return "already_closed"
    if any(
        token in low
        for token in (
            "workspace gate acquisition failed",
            "database is locked",
            "lock busy",
            "lock is held",
            "could not acquire lock",
            "failed to acquire lock",
            "cannot acquire lock",
            "embeddeddolt/.lock",
            "embeddeddolt.gate.lock",
            "another bd process",
            "resource temporarily unavailable",
        )
    ):
        return "lock_busy"
    if "incomplete database directory" in low or "repo_state.json" in low:
        return "incomplete_db"
    return "other"


def _is_unknown_readonly_flag(proc: subprocess.CompletedProcess[str]) -> bool:
    combined = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    if "readonly" not in combined:
        return False
    return any(
        marker in combined
        for marker in (
            "unknown flag",
            "flag provided but not defined",
            "unrecognized",
            "unknown option",
            "no such option",
        )
    )


def _dolt_root_needs_ro_fallback() -> bool:
    raw_root = os.environ.get("DOLT_ROOT_PATH", "").strip()
    try:
        if raw_root:
            candidate = Path(raw_root).expanduser()
            while not candidate.exists() and candidate.parent != candidate:
                candidate = candidate.parent
        else:
            home = Path.home()
            dolt_dir = home / ".dolt"
            candidate = dolt_dir if dolt_dir.exists() else home
        return not os.access(candidate, os.W_OK)
    except OSError:
        return True


def _is_dolt_root_ro_error(proc: subprocess.CompletedProcess[str]) -> bool:
    combined = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    has_ro_err = "read-only file system" in combined or "permission denied" in combined
    has_dolt_marker = ".dolt" in combined or "failed to load database configuration" in combined
    return has_ro_err and has_dolt_marker


def _run_bd_readonly(
    repo_path: str | Path,
    subcmd: Sequence[str],
    *,
    timeout: float,
    run_fn: Any = None,
    max_lock_retries: int = 1,
    sleep_fn: Callable[[float], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a read-only `bd` command with `--readonly`, unknown-flag fallback, and `lock_busy` retry."""
    runner = run_fn or subprocess.run
    sleeper = sleep_fn or time.sleep
    use_readonly = True
    use_temp_dolt_root = _dolt_root_needs_ro_fallback()
    temp_dolt_root: str | None = None
    attempt = 0
    with ExitStack() as stack:
        while True:
            cmd = ["bd", "--readonly", *subcmd] if use_readonly else ["bd", *subcmd]
            kwargs: dict[str, Any] = {
                "cwd": str(repo_path),
                "capture_output": True,
                "text": True,
                "timeout": timeout,
                "check": False,
            }
            if use_temp_dolt_root:
                if temp_dolt_root is None:
                    temp_dolt_root = stack.enter_context(tempfile.TemporaryDirectory(prefix="factory-dolt-ro-"))
                kwargs["env"] = {**os.environ, "DOLT_ROOT_PATH": temp_dolt_root}
            proc = runner(cmd, **kwargs)
            if proc.returncode == 0:
                return proc
            if use_readonly and _is_unknown_readonly_flag(proc):
                use_readonly = False
                continue
            if not use_temp_dolt_root and _is_dolt_root_ro_error(proc):
                use_temp_dolt_root = True
                continue
            combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
            if classify_bd_error(combined) == "lock_busy" and attempt < max_lock_retries:
                attempt += 1
                sleeper(0.25)
                continue
            return proc


def _resolve_beads_dir(root: Path) -> tuple[Path, str | None]:
    beads_dir = root / ".beads"
    redirect_file = beads_dir / "redirect"
    if redirect_file.is_file():
        try:
            raw_target = redirect_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_target = ""
        if raw_target:
            target = Path(raw_target).expanduser()
            if not target.is_absolute():
                target = (beads_dir / target).resolve()
            else:
                target = target.resolve()
            if target.is_dir():
                return (target, str(target))
            return (beads_dir, str(target))
    return (beads_dir, None)


def inspect_embeddeddolt_layout(repo_path: str | Path) -> dict[str, Any]:
    """Inspect `.beads/embeddeddolt/` layout and lock files on disk without spawning subprocesses."""
    raw = Path(repo_path).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw
    beads_dir, redirect_target = _resolve_beads_dir(root)
    metadata_path = beads_dir / "metadata.json"
    metadata: dict[str, Any] = {"dolt_mode": "", "dolt_database": "", "backend": ""}
    metadata_valid = False
    if metadata_path.is_file():
        try:
            loaded = json.loads(metadata_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                metadata_valid = True
                metadata["dolt_mode"] = str(loaded.get("dolt_mode") or "").strip()
                metadata["dolt_database"] = str(loaded.get("dolt_database") or "").strip()
                metadata["backend"] = str(loaded.get("backend") or "").strip()
        except (OSError, ValueError):
            metadata_valid = False

    active_db_name = metadata["dolt_database"]
    embedded_dir = beads_dir / "embeddeddolt"
    databases: list[dict[str, Any]] = []
    if embedded_dir.is_dir():
        try:
            entries = sorted(embedded_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            dolt_dir = entry / ".dolt"
            repo_state_path = dolt_dir / "repo_state.json"
            manifest_path = dolt_dir / "noms" / "manifest"
            has_dolt_dir = dolt_dir.is_dir()
            has_repo_state = False
            if repo_state_path.is_file():
                try:
                    raw_state = repo_state_path.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_state:
                        parsed_state = json.loads(raw_state)
                        has_repo_state = isinstance(parsed_state, dict)
                except (OSError, ValueError):
                    has_repo_state = False
            has_manifest = False
            if manifest_path.is_file():
                try:
                    has_manifest = manifest_path.stat().st_size > 0
                except OSError:
                    has_manifest = False
            healthy = has_dolt_dir and has_repo_state and has_manifest
            if active_db_name:
                if entry.name == active_db_name:
                    classification = "healthy_active" if healthy else "incomplete_active"
                else:
                    classification = "healthy_extra" if healthy else "incomplete_inactive"
            else:
                classification = "healthy_extra" if healthy else "incomplete_unknown"
            databases.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "classification": classification,
                    "healthy": healthy,
                    "has_dolt_dir": has_dolt_dir,
                    "has_repo_state": has_repo_state,
                    "has_manifest": has_manifest,
                }
            )

    lock_candidates = (
        embedded_dir / ".lock",
        beads_dir / "embeddeddolt.gate.lock",
        beads_dir / "backup.lock",
    )
    lock_files = [str(p) for p in lock_candidates if p.exists()]

    incomplete_inactive_dirs = [
        d["name"] for d in databases if d["classification"] == "incomplete_inactive"
    ]
    active_database_healthy = any(d["classification"] == "healthy_active" for d in databases)
    incomplete_active = any(d["classification"] == "incomplete_active" for d in databases)

    warnings: list[str] = []
    if embedded_dir.is_dir() and not metadata_valid:
        warnings.append("metadata.json missing or invalid; active dolt_database unknown")
    if incomplete_active:
        warnings.append(f"active embeddeddolt database '{active_db_name}' is incomplete")
    for name in incomplete_inactive_dirs:
        warnings.append(f"incomplete inactive embeddeddolt directory: {name}")
    for d in databases:
        if d["classification"] == "incomplete_unknown":
            warnings.append(f"incomplete embeddeddolt directory with unknown active DB: {d['name']}")

    return {
        "beads_dir": str(beads_dir),
        "redirect_target": redirect_target,
        "metadata": metadata,
        "databases": databases,
        "lock_files": lock_files,
        "incomplete_inactive_dirs": incomplete_inactive_dirs,
        "active_database_healthy": active_database_healthy,
        "incomplete_active": incomplete_active,
        "warnings": warnings,
    }


def _extract_conflicted_tables(parsed: Any) -> list[str]:
    tables: list[str] = []
    seen: set[str] = set()
    items: list[Any] = []
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        for key in ("conflicted_tables", "tables"):
            if isinstance(parsed.get(key), list):
                items.extend(parsed[key])
        if isinstance(parsed.get("conflicts"), list):
            items.extend(parsed["conflicts"])
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("table") or item.get("table_name") or item.get("name") or "").strip()
            if name and name not in seen:
                seen.add(name)
                tables.append(name)
        elif isinstance(item, str) and item.strip() and item.strip() not in seen:
            seen.add(item.strip())
            tables.append(item.strip())
    return tables


def _count_conflicts(parsed: Any) -> int:
    if isinstance(parsed, list):
        return len(parsed)
    if isinstance(parsed, dict):
        conflicts_val = parsed.get("conflicts")
        if isinstance(conflicts_val, int) and not isinstance(conflicts_val, bool):
            return max(0, int(conflicts_val))
        if isinstance(conflicts_val, list):
            return len(conflicts_val)
        if isinstance(parsed.get("count"), int) and not isinstance(parsed.get("count"), bool):
            return max(0, int(parsed["count"]))
        if isinstance(parsed.get("total"), int) and not isinstance(parsed.get("total"), bool):
            return max(0, int(parsed["total"]))
    return 0


def _detect_uncommitted_from_vc_status(parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return False
    for key in ("dirty", "has_uncommitted", "staged", "unstaged", "uncommitted", "changes", "modified", "tables"):
        val = parsed.get(key)
        if isinstance(val, bool):
            if val:
                return True
        elif isinstance(val, (list, dict, set, tuple)):
            if len(val) > 0:
                return True
        elif isinstance(val, (int, float)):
            if val > 0:
                return True
        elif isinstance(val, str):
            if val.strip() and val.strip().lower() not in ("false", "0", "none", "clean"):
                return True
    return False


def probe_bd_dolt_state(
    repo_path: str | Path,
    *,
    timeout: float = 15.0,
    run_fn: Any = None,
) -> dict[str, Any]:
    """Probe live `bd --readonly conflicts list --json` and `bd --readonly vc status --json` state."""
    raw = Path(repo_path).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw

    conflicts = 0
    merging = False
    conflicted_tables: list[str] = []
    branch = ""
    commit = ""
    has_uncommitted = False
    warnings: list[str] = []
    errors: list[str] = []

    try:
        c_proc = _run_bd_readonly(root, ["conflicts", "list", "--json"], timeout=timeout, run_fn=run_fn)
        warnings.extend(extract_bd_warnings(c_proc.stdout, c_proc.stderr))
        if c_proc.returncode == 0:
            c_parsed = _extract_json(c_proc.stdout or "")
            if c_parsed is not None:
                conflicts = _count_conflicts(c_parsed)
                conflicted_tables = _extract_conflicted_tables(c_parsed)
                if isinstance(c_parsed, dict):
                    blockers = c_parsed.get("blockers")
                    if bool(c_parsed.get("merging") or c_parsed.get("is_merging")) or (
                        isinstance(blockers, dict) and bool(blockers.get("merging") or blockers.get("is_merging"))
                    ):
                        merging = True
        else:
            err = (c_proc.stderr or c_proc.stdout or f"bd conflicts list exited {c_proc.returncode}").strip()
            errors.append(err)
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"bd conflicts list failed: {exc}")

    try:
        s_proc = _run_bd_readonly(root, ["vc", "status", "--json"], timeout=timeout, run_fn=run_fn)
        warnings.extend(extract_bd_warnings(s_proc.stdout, s_proc.stderr))
        if s_proc.returncode == 0:
            s_parsed = _extract_json(s_proc.stdout or "")
            if isinstance(s_parsed, dict):
                branch = str(s_parsed.get("branch") or s_parsed.get("current_branch") or "").strip()
                commit = str(s_parsed.get("commit") or s_parsed.get("head") or s_parsed.get("commit_hash") or "").strip()
                if bool(s_parsed.get("merging") or s_parsed.get("is_merging") or s_parsed.get("in_merge")):
                    merging = True
                has_uncommitted = _detect_uncommitted_from_vc_status(s_parsed)
        else:
            err = (s_proc.stderr or s_proc.stdout or f"bd vc status exited {s_proc.returncode}").strip()
            errors.append(err)
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"bd vc status failed: {exc}")

    dedup_warnings: list[str] = []
    seen_w: set[str] = set()
    for w in warnings:
        if w not in seen_w:
            seen_w.add(w)
            dedup_warnings.append(w)

    return {
        "conflicts": conflicts,
        "merging": merging,
        "conflicted_tables": conflicted_tables,
        "branch": branch,
        "commit": commit,
        "has_uncommitted": has_uncommitted,
        "warnings": dedup_warnings,
        "errors": errors,
        "probe_ok": len(errors) == 0,
    }


_HOOK_SKIP_SUFFIXES: tuple[str, ...] = (".backup", ".bak", ".old", ".orig", ".sample")
_BEADS_INTEGRATION_BEGIN_RE = re.compile(r"^#\s*---\s*BEGIN BEADS INTEGRATION\b", re.MULTILINE)
_HOOK_READ_MAX_BYTES = 512 * 1024


def inspect_beads_python_hooks(repo_path: str | Path) -> dict[str, Any]:
    """Detect Python git hooks with an appended POSIX shell BEADS INTEGRATION block."""
    raw = Path(repo_path).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw

    local_hooks_path = ""
    resolved_hooks_path: Path | None = None
    warnings: list[str] = []

    if (root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "config", "--local", "--get", "core.hooksPath"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0:
                local_hooks_path = proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f"failed to read repo-local core.hooksPath: {exc}")

    candidate_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    if local_hooks_path:
        raw_hooks = Path(local_hooks_path).expanduser()
        cand = raw_hooks if raw_hooks.is_absolute() else (root / raw_hooks)
        try:
            resolved_cand = cand.resolve()
        except OSError:
            resolved_cand = cand
        if resolved_cand.is_dir():
            resolved_hooks_path = resolved_cand
            key = str(resolved_cand)
            if key not in seen_dirs:
                seen_dirs.add(key)
                candidate_dirs.append(resolved_cand)

    beads_hooks_dir = root / ".beads" / "hooks"
    try:
        resolved_beads_hooks = beads_hooks_dir.resolve()
    except OSError:
        resolved_beads_hooks = beads_hooks_dir
    if resolved_beads_hooks.is_dir():
        key = str(resolved_beads_hooks)
        if key not in seen_dirs:
            seen_dirs.add(key)
            candidate_dirs.append(resolved_beads_hooks)

    corrupted_python_hooks: list[dict[str, Any]] = []
    for cand_dir in candidate_dirs:
        is_active = resolved_hooks_path is not None and cand_dir == resolved_hooks_path
        try:
            entries = sorted(cand_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            warnings.append(f"failed to list hook directory {cand_dir}: {exc}")
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.name.lower().endswith(_HOOK_SKIP_SUFFIXES):
                continue
            try:
                if not entry.is_file():
                    continue
                with entry.open("rb") as fh:
                    raw_bytes = fh.read(_HOOK_READ_MAX_BYTES)
            except OSError as exc:
                warnings.append(f"failed to read hook {entry}: {exc}")
                continue
            text = raw_bytes.decode("utf-8", errors="replace")
            first_line = text.splitlines()[0] if text else ""
            if not (first_line.startswith("#!") and "python" in first_line.lower()):
                continue
            if not _BEADS_INTEGRATION_BEGIN_RE.search(text):
                continue
            has_backup = (cand_dir / f"{entry.name}.backup").is_file()
            corrupted_python_hooks.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "directory": str(cand_dir),
                    "is_active_hooks_path": is_active,
                    "has_backup": has_backup,
                }
            )

    if corrupted_python_hooks:
        names = ", ".join(item["name"] for item in corrupted_python_hooks)
        warnings.append(
            f"Python git hook(s) contain appended POSIX shell BEADS INTEGRATION block: {names}"
        )

    return {
        "local_hooks_path": local_hooks_path,
        "resolved_hooks_path": str(resolved_hooks_path) if resolved_hooks_path is not None else None,
        "scanned_dirs": [str(d) for d in candidate_dirs],
        "corrupted_python_hooks": corrupted_python_hooks,
        "warnings": warnings,
    }


def diagnose_beads_dolt(
    repo_path: str | Path,
    *,
    timeout: float = 15.0,
    run_fn: Any = None,
) -> dict[str, Any]:
    """Diagnose `.beads/embeddeddolt/` layout and live Dolt conflict/working-set state."""
    raw = Path(repo_path).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw

    layout = inspect_embeddeddolt_layout(root)
    probe = probe_bd_dolt_state(root, timeout=timeout, run_fn=run_fn)
    hooks = inspect_beads_python_hooks(root)

    issues: list[str] = []
    recommended_actions: list[str] = []

    if layout["incomplete_active"]:
        issues.append(f"Active embeddeddolt database '{layout['metadata'].get('dolt_database')}' is incomplete")
    if layout["incomplete_inactive_dirs"]:
        issues.append(
            f"Incomplete inactive embeddeddolt directories: {', '.join(layout['incomplete_inactive_dirs'])}"
        )
        if layout["active_database_healthy"]:
            recommended_actions.append(
                f"factory-ctl bead repair --repo {root} --quarantine-incomplete"
            )
    if probe["conflicts"] > 0:
        tables = ", ".join(probe["conflicted_tables"]) or "unknown"
        issues.append(f"Live Dolt merge conflicts ({probe['conflicts']}) on tables: {tables}")
        recommended_actions.append(
            f"factory-ctl bead repair --repo {root} --resolve-conflicts theirs"
        )
    elif probe["merging"]:
        issues.append("Dolt merge in progress with 0 remaining conflicts (needs --conclude)")
        recommended_actions.append(f"factory-ctl bead repair --repo {root}")
    if probe["has_uncommitted"]:
        issues.append("Dolt working set has uncommitted changes")
        recommended_actions.append(f"factory-ctl bead repair --repo {root}")
    if hooks["corrupted_python_hooks"]:
        hook_names = ", ".join(item["name"] for item in hooks["corrupted_python_hooks"])
        issues.append(
            f"Corrupted Python git hook(s) with appended POSIX shell BEGIN BEADS INTEGRATION block: {hook_names}"
        )
        recommended_actions.append(
            "Strip '# --- BEGIN BEADS INTEGRATION ... ---' ... '# --- END BEADS INTEGRATION ... ---' "
            "from affected Python hook(s) (or restore from .backup siblings) and verify with python3 -m py_compile"
        )
    for err in probe["errors"]:
        issues.append(err)

    if layout["incomplete_active"]:
        status = "incomplete_active"
    elif probe["conflicts"] > 0 or probe["merging"]:
        status = "conflicts"
    elif probe["errors"]:
        status = "error"
    elif (
        layout["incomplete_inactive_dirs"]
        or layout["warnings"]
        or probe["warnings"]
        or probe["has_uncommitted"]
        or hooks["corrupted_python_hooks"]
        or hooks["warnings"]
    ):
        status = "warning"
    else:
        status = "healthy"

    return {
        "repo": root.name,
        "repo_path": str(root),
        "status": status,
        "issues": issues,
        "recommended_actions": recommended_actions,
        "layout": layout,
        "probe": probe,
        "hooks": hooks,
    }


def _validate_conflict_strategy(conflict_strategy: str | None) -> str | None:
    if conflict_strategy is None:
        return None
    cleaned = str(conflict_strategy).strip().lower()
    if not cleaned:
        return None
    if cleaned not in _VALID_CONFLICT_STRATEGIES:
        raise ValueError(f"Invalid conflict_strategy {conflict_strategy!r}; expected 'ours', 'theirs', or None")
    return cleaned


def recover_beads_dolt(
    repo_path: str | Path,
    *,
    conflict_strategy: str | None = None,
    quarantine_incomplete: bool = False,
    commit_dirty: bool = True,
    dry_run: bool = False,
    timeout: float = 30.0,
    run_fn: Any = None,
) -> dict[str, Any]:
    """Safely diagnose and recover embedded Dolt merge/dirty/incomplete-sibling state."""
    strategy = _validate_conflict_strategy(conflict_strategy)
    raw = Path(repo_path).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw
    runner = run_fn or subprocess.run

    actions: list[dict[str, Any]] = []
    error = ""
    ok = True
    status = "healthy"
    layout = inspect_embeddeddolt_layout(root)
    before: dict[str, Any] = {
        "conflicts": 0,
        "merging": False,
        "conflicted_tables": [],
        "branch": "",
        "commit": "",
        "has_uncommitted": False,
        "warnings": [],
        "errors": [],
        "probe_ok": False,
    }
    after = dict(before)

    def _run_recovery_cmd(cmd: list[str]) -> tuple[subprocess.CompletedProcess[str] | None, str]:
        try:
            proc = runner(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout, check=False)
            return (proc, "")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return (None, str(exc))

    lock_cm = None
    try:
        lock_cm = nullcontext() if dry_run else _repo_bd_lock(root, timeout=timeout)
        lock_cm.__enter__()
    except OSError as exc:
        err = f"recover_beads_dolt failed acquiring repo lock: {exc}"
        return {
            "ok": False,
            "status": "error",
            "dry_run": dry_run,
            "repo": root.name,
            "repo_path": str(root),
            "actions": actions,
            "layout": layout,
            "before": before,
            "after": after,
            "warnings": list(layout.get("warnings", [])),
            "error": err,
        }

    try:
        layout = inspect_embeddeddolt_layout(root)
        if quarantine_incomplete:
            if layout["active_database_healthy"] and layout["incomplete_inactive_dirs"]:
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                quarantine_root = Path(layout["beads_dir"]) / ".quarantine"
                for dir_name in layout["incomplete_inactive_dirs"]:
                    src = Path(layout["beads_dir"]) / "embeddeddolt" / dir_name
                    dst = quarantine_root / f"embeddeddolt-{dir_name}-{ts}"
                    suffix = 1
                    while dst.exists():
                        dst = quarantine_root / f"embeddeddolt-{dir_name}-{ts}-{suffix}"
                        suffix += 1
                    if dry_run:
                        actions.append(
                            {"action": "quarantine_incomplete", "src": str(src), "dst": str(dst), "status": "planned"}
                        )
                    else:
                        try:
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(src), str(dst))
                            actions.append(
                                {"action": "quarantine_incomplete", "src": str(src), "dst": str(dst), "ok": True}
                            )
                        except OSError as exc:
                            ok = False
                            status = "error"
                            error = f"Failed to quarantine {src} to {dst}: {exc}"
                            actions.append(
                                {"action": "quarantine_incomplete", "src": str(src), "dst": str(dst), "ok": False, "error": str(exc)}
                            )
            elif layout["incomplete_inactive_dirs"]:
                ok = False
                status = "refused_unhealthy_active"
                error = (
                    "Refused to quarantine incomplete sibling directories because active embeddeddolt database "
                    "is not healthy"
                )
                actions.append(
                    {
                        "action": "quarantine_incomplete",
                        "ok": False,
                        "skipped": True,
                        "reason": "active_database_not_healthy",
                    }
                )

        before = probe_bd_dolt_state(root, timeout=min(timeout, 15.0), run_fn=runner)

        if ok:
            if before["conflicts"] == 0 and before["merging"]:
                cmd = ["bd", "conflicts", "resolve", "--conclude"]
                if dry_run:
                    actions.append({"action": "conclude_merge", "cmd": cmd, "status": "planned"})
                    status = "would_recover"
                else:
                    proc, call_err = _run_recovery_cmd(cmd)
                    if proc is None:
                        ok = False
                        status = "error"
                        error = f"bd conflicts resolve --conclude failed: {call_err}"
                        actions.append({"action": "conclude_merge", "cmd": cmd, "ok": False, "error": error})
                    elif proc.returncode != 0:
                        ok = False
                        status = "error"
                        error = (proc.stderr or proc.stdout or f"bd conflicts resolve --conclude exited {proc.returncode}").strip()
                        actions.append({"action": "conclude_merge", "cmd": cmd, "ok": False, "error": error})
                    else:
                        actions.append({"action": "conclude_merge", "cmd": cmd, "ok": True})
                        status = "recovered"
            elif before["conflicts"] > 0:
                if strategy in _VALID_CONFLICT_STRATEGIES:
                    cmd = ["bd", "conflicts", "resolve", "--all", f"--{strategy}"]
                    if dry_run:
                        actions.append({"action": f"resolve_conflicts_{strategy}", "cmd": cmd, "status": "planned"})
                        status = "would_recover"
                    else:
                        proc, call_err = _run_recovery_cmd(cmd)
                        if proc is None:
                            ok = False
                            status = "error"
                            error = f"bd conflicts resolve failed: {call_err}"
                            actions.append({"action": f"resolve_conflicts_{strategy}", "cmd": cmd, "ok": False, "error": error})
                        elif proc.returncode != 0:
                            ok = False
                            status = "error"
                            error = (proc.stderr or proc.stdout or f"bd conflicts resolve exited {proc.returncode}").strip()
                            actions.append({"action": f"resolve_conflicts_{strategy}", "cmd": cmd, "ok": False, "error": error})
                        else:
                            actions.append({"action": f"resolve_conflicts_{strategy}", "cmd": cmd, "ok": True})
                            mid = probe_bd_dolt_state(root, timeout=min(timeout, 15.0), run_fn=runner)
                            if mid["conflicts"] == 0 and mid["merging"]:
                                c_cmd = ["bd", "conflicts", "resolve", "--conclude"]
                                c_proc, c_call_err = _run_recovery_cmd(c_cmd)
                                if c_proc is None:
                                    ok = False
                                    status = "error"
                                    error = f"bd conflicts resolve --conclude failed: {c_call_err}"
                                    actions.append({"action": "conclude_merge", "cmd": c_cmd, "ok": False, "error": error})
                                elif c_proc.returncode != 0:
                                    ok = False
                                    status = "error"
                                    error = (c_proc.stderr or c_proc.stdout or f"bd conflicts resolve --conclude exited {c_proc.returncode}").strip()
                                    actions.append({"action": "conclude_merge", "cmd": c_cmd, "ok": False, "error": error})
                                else:
                                    actions.append({"action": "conclude_merge", "cmd": c_cmd, "ok": True})
                                    status = "recovered"
                            else:
                                status = "recovered" if mid["conflicts"] == 0 else "error"
                                ok = mid["conflicts"] == 0
                                if not ok:
                                    error = f"{mid['conflicts']} conflicts remain after --{strategy}"
                else:
                    ok = False
                    status = "conflicts_require_strategy"
                    tables = ", ".join(before["conflicted_tables"]) or "unknown"
                    error = (
                        f"{before['conflicts']} live Dolt merge conflict(s) on tables [{tables}]; "
                        f"pass --resolve-conflicts ours|theirs (or inspect with `factory-ctl bead doctor --repo {root}`)"
                    )
            elif commit_dirty and before["has_uncommitted"]:
                cmd = ["bd", "dolt", "commit", "-m", "factory: commit pending beads working set"]
                if dry_run:
                    actions.append({"action": "commit_dirty", "cmd": cmd, "status": "planned"})
                    status = "would_recover"
                else:
                    proc, call_err = _run_recovery_cmd(cmd)
                    if proc is None:
                        ok = False
                        status = "error"
                        error = f"bd dolt commit failed: {call_err}"
                        actions.append({"action": "commit_dirty", "cmd": cmd, "ok": False, "error": error})
                    else:
                        combined = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
                        if proc.returncode != 0 and "nothing to commit" not in combined:
                            ok = False
                            status = "error"
                            error = (proc.stderr or proc.stdout or f"bd dolt commit exited {proc.returncode}").strip()
                            actions.append({"action": "commit_dirty", "cmd": cmd, "ok": False, "error": error})
                        else:
                            actions.append({"action": "commit_dirty", "cmd": cmd, "ok": True})
                            status = "recovered"
            elif dry_run and any(a.get("status") == "planned" for a in actions):
                status = "would_recover"
            elif not dry_run and any(a.get("ok") is True for a in actions):
                status = "recovered"

        after = before if dry_run else probe_bd_dolt_state(root, timeout=min(timeout, 15.0), run_fn=runner)
        if not dry_run and quarantine_incomplete:
            layout = inspect_embeddeddolt_layout(root)
    finally:
        lock_cm.__exit__(None, None, None)

    warnings = list(dict.fromkeys([*layout.get("warnings", []), *before.get("warnings", []), *after.get("warnings", [])]))
    return {
        "ok": ok,
        "status": status,
        "dry_run": dry_run,
        "repo": root.name,
        "repo_path": str(root),
        "actions": actions,
        "layout": layout,
        "before": before,
        "after": after,
        "warnings": warnings,
        "error": error,
    }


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
        closed_at=str(raw.get("closed_at") or ""),
        close_reason=str(raw.get("close_reason") or ""),
        dependency_count=_parse_int(raw.get("dependency_count"), 0),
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


def iter_code_repo_candidates(code_dir: Path) -> list[Path]:
    """Return 1-level `code/*` dirs followed by 2-level dirs under non-repo containers."""
    if not code_dir.is_dir():
        return []
    try:
        code_children = sorted(
            (child for child in code_dir.iterdir() if child.is_dir() and not child.name.startswith(".")),
            key=lambda p: p.name,
        )
    except OSError:
        return []
    nested_children: list[Path] = []
    for child in code_children:
        if (child / ".git").exists() or (child / ".beads").exists():
            continue
        try:
            nested = sorted(
                (sub for sub in child.iterdir() if sub.is_dir() and not sub.name.startswith(".")),
                key=lambda p: p.name,
            )
        except OSError:
            nested = []
        nested_children.extend(nested)
    return [*code_children, *nested_children]


def discover_local_bead_repos(
    home: Path | None = None,
    *,
    extra_repos: Iterable[str | Path] = (),
) -> list[Path]:
    """Discover local git repositories with a non-redirected `.beads` directory."""
    base_home = Path(home).expanduser() if home is not None else Path.home()
    candidates: list[Path] = [base_home / "dotfiles", base_home / "ansible"]
    candidates.extend(iter_code_repo_candidates(base_home / "code"))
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


def _list_repo_beads_with_closed(
    repo_root: str | Path,
    *,
    limit: int = 0,
    timeout: float = 10.0,
) -> tuple[list[BeadIssue], dict[str, str], str | None]:
    """List open beads and a canonical `closed_issues` index for `repo_root`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)

    subcmd = ["list"]
    if limit == 0:
        subcmd.append("--all")
    subcmd.extend(["--brief", "--skip-labels", "--limit", str(limit), "--json"])

    try:
        proc = _run_bd_readonly(repo_path, subcmd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ([], {}, str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd list exited with code {proc.returncode}").strip()
        return ([], {}, err)

    parsed = _extract_json(proc.stdout)
    if parsed is None:
        if proc.stdout.strip():
            return ([], {}, "malformed JSON from bd list")
        return ([], {}, None)

    if not isinstance(parsed, (list, dict)) or (
        isinstance(parsed, dict) and parsed.get("issues") is not None and not isinstance(parsed.get("issues"), list)
    ):
        return ([], {}, "unexpected JSON payload from bd list")

    canon_repo = canonical_repo_name(repo_name, repo_path)
    issues: list[BeadIssue] = []
    closed_index: dict[str, str] = {}
    for item in _extract_issue_list(parsed):
        if not item.get("id"):
            continue
        issue = _issue_from_dict(item, repo=repo_name, repo_path=repo_path)
        if issue.status.strip().lower() in EXCLUDED_STATUSES:
            closed_ts = str(item.get("closed_at") or issue.updated_at or issue.created_at or "")
            key = f"{canon_repo}:{issue.id}"
            closed_index[key] = _fresher_timestamp(closed_index.get(key, ""), closed_ts)
            continue
        issues.append(issue)

    return (issues, closed_index, None)


def list_open_beads(
    repo_root: str | Path,
    *,
    limit: int = 0,
    timeout: float = 25.0,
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
        proc = _run_bd_readonly(
            repo_path,
            ["list", "--brief", "--skip-labels", "--limit", str(limit), "--json"],
            timeout=timeout,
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


def list_closed_beads(
    repo_root: str | Path,
    *,
    closed_after: str = "",
    limit: int = 0,
    timeout: float = 25.0,
) -> tuple[list[BeadIssue], str | None]:
    """List closed/tombstone beads for `repo_root`, optionally bounded by `closed_after`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_name = resolved.name or str(resolved)
    repo_path = str(resolved)

    subcmd = ["list", "--status", "closed", "--skip-labels", "--limit", str(limit), "--json"]
    after = str(closed_after or "").strip()
    if after:
        subcmd.extend(["--closed-after", after])

    try:
        proc = _run_bd_readonly(repo_path, subcmd, timeout=timeout)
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
        issue = _issue_from_dict(item, default_status="closed", repo=repo_name, repo_path=repo_path)
        if issue.status.strip().lower() not in EXCLUDED_STATUSES:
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
    timeout: float = 20.0,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[BeadDetail | None, str | None]:
    """Fetch full details for `issue_id` via `bd --readonly show <issue_id> --json`."""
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
        proc = _run_bd_readonly(
            repo_path,
            ["show", clean_id, "--json"],
            timeout=timeout,
            max_lock_retries=1,
            sleep_fn=sleep_fn,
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
        closed_at=str(raw.get("closed_at") or ""),
        close_reason=str(raw.get("close_reason") or ""),
    )
    return (detail, None)


def has_onboarded_beads(repo_root: str | Path) -> bool:
    """Return True when `repo_root` exists as a directory with an onboarded `.beads/` store."""
    raw = Path(repo_root).expanduser()
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = raw
    if not resolved.is_dir():
        return False
    beads_dir, redirect_target = _resolve_beads_dir(resolved)
    if redirect_target is not None:
        return Path(redirect_target).is_dir()
    return beads_dir.is_dir()


def get_fresh_bead_status(
    repo_root: str | Path,
    issue_id: str,
    *,
    timeout: float = 8.0,
    run_fn: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[str | None, str | None]:
    """Fetch live normalized status for `issue_id` via `bd --readonly show <id> --json`."""
    clean_id = str(issue_id or "").strip()
    if not clean_id:
        return (None, "missing issue_id")

    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path

    if run_fn is None:
        if not resolved.is_dir():
            return (None, "repo_not_found")
        if not has_onboarded_beads(resolved):
            return (None, "missing_beads")

    try:
        proc = _run_bd_readonly(
            resolved,
            ["show", clean_id, "--json"],
            timeout=timeout,
            run_fn=run_fn,
            max_lock_retries=1,
            sleep_fn=sleep_fn,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (None, str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd show exited with code {proc.returncode}").strip()
        return (None, err)

    parsed = _extract_json(proc.stdout)
    if parsed is None:
        if (proc.stdout or "").strip():
            return (None, "malformed JSON from bd show")
        return (None, "empty output from bd show")

    raw = _extract_single_issue_dict(parsed)
    if raw is None:
        return (None, f"issue {clean_id} not found in bd show output")

    status = str(raw.get("status") or "").strip().lower()
    if not status:
        return (None, "missing status in bd show output")
    return (status, None)


def get_fresh_bead_snapshot(
    repo_root: str | Path,
    issue_id: str,
    *,
    timeout: float = 8.0,
    run_fn: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch a normalized single-call snapshot for `issue_id` via `bd --readonly show <id> --json`."""
    clean_id = str(issue_id or "").strip()
    if not clean_id:
        return (None, "missing issue_id")

    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path

    if run_fn is None:
        if not resolved.is_dir():
            return (None, "repo_not_found")
        if not has_onboarded_beads(resolved):
            return (None, "missing_beads")

    try:
        proc = _run_bd_readonly(
            resolved,
            ["show", clean_id, "--json"],
            timeout=timeout,
            run_fn=run_fn,
            max_lock_retries=1,
            sleep_fn=sleep_fn,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (None, str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd show exited with code {proc.returncode}").strip()
        return (None, err)

    parsed = _extract_json(proc.stdout)
    if parsed is None:
        if (proc.stdout or "").strip():
            return (None, "malformed JSON from bd show")
        return (None, "empty output from bd show")

    raw = _extract_single_issue_dict(parsed)
    if raw is None:
        return (None, f"issue {clean_id} not found in bd show output")

    snapshot: dict[str, Any] = {
        "id": str(raw.get("id") or clean_id).strip(),
        "status": str(raw.get("status") or "").strip().lower(),
        "title": str(raw.get("title") or ""),
        "description": str(raw.get("description") or ""),
        "notes": str(raw.get("notes") or ""),
        "labels": list(_normalize_labels(raw.get("labels"))),
        "parent": str(raw.get("parent") or "").strip(),
        "dependencies": list(raw.get("dependencies")) if isinstance(raw.get("dependencies"), list) else [],
        "blocked_by": list(raw.get("blocked_by")) if isinstance(raw.get("blocked_by"), list) else [],
    }
    return (snapshot, None)


_BEADS_CACHE_VERSION = 1
_BEADS_CACHE_LOCK = threading.Lock()
_BEADS_MEM_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}


def default_beads_cache_path() -> Path:
    env_path = os.environ.get("FACTORY_BEADS_CACHE", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local/state")
    return base / "factory" / "beads-cache.json"


def _stat_marker(path: Path, *, content_only_max: int = 0) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if content_only_max > 0 and st.st_size <= content_only_max:
        try:
            digest = hashlib.sha1(path.read_bytes()).hexdigest()[:16]
            return f"{st.st_size}:{digest}"
        except OSError:
            pass
    return f"{st.st_mtime_ns}:{st.st_size}"


def _fingerprint_beads_dir(beads_dir: Path, parts: list[str], prefix: str) -> None:
    lt_mark = _stat_marker(beads_dir / "last-touched", content_only_max=256)
    if lt_mark is not None:
        parts.append(f"{prefix}last-touched={lt_mark}")
    for rel in ("issues.jsonl", "beads.db", "beads.db-wal", "beads.db-shm"):
        mark = _stat_marker(beads_dir / rel)
        if mark is not None:
            parts.append(f"{prefix}{rel}={mark}")
    for engine in ("embeddeddolt", "dolt"):
        eng_dir = beads_dir / engine
        if not eng_dir.is_dir():
            continue
        try:
            children = sorted(eng_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            dolt_dir = child / ".dolt"
            if not dolt_dir.is_dir():
                continue
            manifest = dolt_dir / "noms" / "manifest"
            m_mark = _stat_marker(manifest, content_only_max=262144)
            if m_mark is not None:
                parts.append(f"{prefix}{engine}/{child.name}/manifest={m_mark}")
            state_mark = _stat_marker(dolt_dir / "repo_state.json", content_only_max=65536)
            if state_mark is not None:
                parts.append(f"{prefix}{engine}/{child.name}/state={state_mark}")


def repo_beads_fingerprint(repo_root: str | Path) -> str:
    """Return a fast mtime/manifest fingerprint for `repo_root/.beads`, or `""` if uncacheable."""
    root = Path(repo_root).expanduser()
    beads_dir = root / ".beads"
    if not beads_dir.is_dir():
        return ""
    parts: list[str] = []
    _fingerprint_beads_dir(beads_dir, parts, "")
    redirect_file = beads_dir / "redirect"
    if redirect_file.is_file():
        try:
            raw_target = redirect_file.read_text(encoding="utf-8").strip()
        except OSError:
            raw_target = ""
        if raw_target:
            target = Path(raw_target).expanduser()
            if not target.is_absolute():
                target = (beads_dir / target).resolve()
            if target.is_dir() and target != beads_dir:
                _fingerprint_beads_dir(target, parts, "redir:")
    if not parts:
        return ""
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:24]


def _load_beads_cache(cache_path: Path) -> dict[str, Any]:
    key = str(cache_path)
    try:
        mtime_ns = cache_path.stat().st_mtime_ns
    except OSError:
        return {"version": _BEADS_CACHE_VERSION, "repos": {}, "labeled": {}}
    with _BEADS_CACHE_LOCK:
        cached = _BEADS_MEM_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == _BEADS_CACHE_VERSION:
            raw.setdefault("repos", {})
            raw.setdefault("labeled", {})
            with _BEADS_CACHE_LOCK:
                _BEADS_MEM_CACHE[key] = (mtime_ns, raw)
            return raw
    except (OSError, ValueError):
        pass
    return {"version": _BEADS_CACHE_VERSION, "repos": {}, "labeled": {}}


def _save_beads_cache(cache_path: Path, data: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
        mtime_ns = cache_path.stat().st_mtime_ns
        with _BEADS_CACHE_LOCK:
            _BEADS_MEM_CACHE[str(cache_path)] = (mtime_ns, data)
    except OSError:
        pass


def _bead_issue_from_cache(raw: dict[str, Any]) -> BeadIssue:
    return BeadIssue(
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or ""),
        status=str(raw.get("status") or ""),
        priority=_parse_priority(raw.get("priority"), 2),
        updated_at=str(raw.get("updated_at") or ""),
        created_at=str(raw.get("created_at") or ""),
        description=str(raw.get("description") or ""),
        issue_type=str(raw.get("issue_type") or "task"),
        assignee=str(raw.get("assignee") or ""),
        repo=str(raw.get("repo") or ""),
        repo_path=str(raw.get("repo_path") or ""),
        machine=str(raw.get("machine") or ""),
    )


def collect_labeled_ready_beads(
    repos: Iterable[str | Path],
    label: str,
    *,
    reader: Callable[[str | Path, str], list[BeadIssue]] | None = None,
    max_workers: int = 8,
    use_cache: bool = True,
    cache_path: Path | None = None,
) -> dict[str, list[str]]:
    """Concurrently collect ready bead IDs carrying `label` across `repos` with fingerprint caching."""
    lbl = str(label or "").strip()
    if not lbl:
        return {}
    unique_repos: list[Path] = []
    seen: set[Path] = set()
    for repo in repos:
        raw_path = Path(repo).expanduser()
        try:
            resolved = raw_path.resolve()
        except OSError:
            resolved = raw_path
        if resolved in seen:
            continue
        seen.add(resolved)
        unique_repos.append(resolved)
    if not unique_repos:
        return {}

    fn = reader or list_labeled_ready_beads
    allow_cache = bool(use_cache and reader is None)
    cpath = cache_path if cache_path is not None else default_beads_cache_path()
    cache_doc = _load_beads_cache(cpath) if allow_cache else {"version": _BEADS_CACHE_VERSION, "repos": {}, "labeled": {}}
    labeled_cache: dict[str, Any] = dict(cache_doc.get("labeled") or {})

    out: dict[str, list[str]] = {}
    to_scan: list[tuple[Path, str]] = []
    for rpath in unique_repos:
        fp = repo_beads_fingerprint(rpath) if allow_cache else ""
        ckey = f"{rpath}::{lbl}"
        if fp:
            entry = labeled_cache.get(ckey)
            if isinstance(entry, dict) and entry.get("fp") == fp and isinstance(entry.get("ids"), list):
                ids = [str(i) for i in entry["ids"] if i]
                if ids:
                    out[str(rpath)] = ids
                continue
        to_scan.append((rpath, fp))

    dirty = False
    if to_scan:
        workers = max(1, min(max_workers, len(to_scan)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [(rpath, fp, pool.submit(fn, str(rpath), lbl)) for rpath, fp in to_scan]
            for rpath, fp, fut in futures:
                try:
                    found = fut.result() or []
                except Exception:
                    found = []
                ids = sorted({b.id for b in found if getattr(b, "id", "")})
                if ids:
                    out[str(rpath)] = ids
                if fp:
                    labeled_cache[f"{rpath}::{lbl}"] = {"fp": fp, "ts": time.time(), "ids": ids}
                    dirty = True

    if allow_cache and dirty:
        updated_doc = dict(cache_doc)
        updated_doc["labeled"] = labeled_cache
        _save_beads_cache(cpath, updated_doc)

    return out


def collect_local_beads(
    repos: Iterable[str | Path],
    *,
    max_workers: int = 8,
    limit_per_repo: int = 0,
    timeout: float = 10.0,
    use_cache: bool = True,
    cache_path: Path | None = None,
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

    cpath = cache_path if cache_path is not None else default_beads_cache_path()
    cache_doc = _load_beads_cache(cpath) if use_cache else {"version": _BEADS_CACHE_VERSION, "repos": {}, "labeled": {}}
    repos_cache: dict[str, Any] = dict(cache_doc.get("repos") or {})

    errors: dict[str, str] = {}
    by_key: dict[tuple[str, str], BeadIssue] = {}
    closed_issues: dict[str, str] = {}
    to_scan: list[tuple[Path, str]] = []
    cache_dirty = False

    def _merge_repo(repo_path: Path, repo_issues: Sequence[BeadIssue], repo_closed: dict[str, str]) -> None:
        for closed_key, closed_ts in repo_closed.items():
            closed_issues[closed_key] = _fresher_timestamp(closed_issues.get(closed_key, ""), closed_ts)
        for issue in repo_issues:
            if issue.status.strip().lower() in EXCLUDED_STATUSES:
                continue
            dedup_key = (issue.repo_path or str(repo_path), issue.id)
            existing = by_key.get(dedup_key)
            if existing is None or issue.sort_key() < existing.sort_key():
                by_key[dedup_key] = issue

    for repo_path in unique_repos:
        fp = repo_beads_fingerprint(repo_path) if use_cache else ""
        ckey = f"{repo_path}::{limit_per_repo}"
        if fp:
            entry = repos_cache.get(ckey)
            if (
                isinstance(entry, dict)
                and entry.get("fp") == fp
                and isinstance(entry.get("issues"), list)
                and isinstance(entry.get("closed_issues"), dict)
            ):
                cached_issues = [_bead_issue_from_cache(item) for item in entry["issues"] if isinstance(item, dict)]
                cached_closed = {str(k): str(v) for k, v in entry["closed_issues"].items()}
                _merge_repo(repo_path, cached_issues, cached_closed)
                continue
        to_scan.append((repo_path, fp))

    if to_scan:
        workers = max(1, min(max_workers, len(to_scan)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                (repo_path, fp, pool.submit(_list_repo_beads_with_closed, repo_path, limit=limit_per_repo, timeout=timeout))
                for repo_path, fp in to_scan
            ]
            for repo_path, fp, future in futures:
                try:
                    repo_issues, repo_closed, err = future.result()
                except Exception as exc:
                    errors[repo_path.name or str(repo_path)] = str(exc)
                    continue
                if err:
                    errors[repo_path.name or str(repo_path)] = err
                else:
                    if fp:
                        repos_cache[f"{repo_path}::{limit_per_repo}"] = {
                            "fp": fp,
                            "ts": time.time(),
                            "issues": [asdict(i) for i in repo_issues],
                            "closed_issues": dict(repo_closed),
                        }
                        cache_dirty = True
                _merge_repo(repo_path, repo_issues, repo_closed)

    if use_cache and cache_dirty:
        updated_doc = dict(cache_doc)
        updated_doc["repos"] = repos_cache
        _save_beads_cache(cpath, updated_doc)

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
        "closed_issues": closed_issues,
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
        err_summary = "; ".join(f"{repo}: {summarize_bd_error(msg)}" for repo, msg in sorted(errors.items()))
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


def _format_bd_failure(
    action_label: str,
    repo_root: Path,
    err_text: str,
    *,
    layout: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> str:
    parts = [f"{action_label} failed: {err_text}"]
    if state and state.get("conflicts", 0) > 0:
        tables = ", ".join(state.get("conflicted_tables") or ()) or "unknown"
        parts.append(f"live_conflicts={state['conflicts']} tables=[{tables}]")
    if layout and layout.get("incomplete_inactive_dirs"):
        parts.append(f"incomplete_inactive_dirs={layout['incomplete_inactive_dirs']}")
    if layout and layout.get("incomplete_active"):
        parts.append("incomplete_active=True")
    parts.append(f"inspect: factory-ctl bead doctor --repo {repo_root}")
    if state and state.get("conflicts", 0) > 0:
        parts.append(f"repair: factory-ctl bead repair --repo {repo_root} --resolve-conflicts theirs")
    elif layout and layout.get("incomplete_inactive_dirs"):
        parts.append(f"repair: factory-ctl bead repair --repo {repo_root} --quarantine-incomplete")
    return " | ".join(parts)


def _run_bd_mutation(
    repo_root: str | Path,
    cmd: list[str],
    *,
    action_label: str,
    issue_id: str = "",
    conflict_strategy: str | None = None,
    timeout: float = 30.0,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
    allow_already_closed_on_retry: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[str]]:
    """Run a mutating `bd` command under `_repo_bd_lock` with bounded lossless Error 1105/lock recovery."""
    strategy = _validate_conflict_strategy(conflict_strategy)
    raw = Path(repo_root).expanduser()
    try:
        root = raw.resolve()
    except OSError:
        root = raw
    sleeper = sleep_fn or time.sleep
    warnings: list[str] = []
    recovery_actions: list[str] = []

    def _add_warnings(stdout: str, stderr: str) -> None:
        for w in extract_bd_warnings(stdout, stderr):
            if w not in warnings:
                warnings.append(w)

    try:
        lock_cm = _repo_bd_lock(root, timeout=timeout)
        lock_cm.__enter__()
    except OSError as exc:
        raise RuntimeError(f"{action_label} failed acquiring repo lock: {exc}") from exc

    try:
        for attempt in range(max_retries + 1):
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                layout = inspect_embeddeddolt_layout(root)
                raise RuntimeError(
                    _format_bd_failure(action_label, root, str(exc), layout=layout)
                ) from exc

            _add_warnings(proc.stdout, proc.stderr)
            if proc.returncode == 0:
                return (proc, warnings, recovery_actions)

            err_text = (proc.stderr or proc.stdout or f"{action_label} exited with code {proc.returncode}").strip()
            kind = classify_bd_error(err_text)

            if kind == "already_closed":
                if allow_already_closed_on_retry and attempt > 0 and issue_id:
                    try:
                        chk = _run_bd_readonly(
                            root,
                            ["show", issue_id, "--json"],
                            timeout=min(timeout, 15.0),
                            sleep_fn=sleeper,
                        )
                        if chk.returncode == 0 and chk.stdout.strip():
                            parsed = _extract_json(chk.stdout)
                            raw_issue = _extract_single_issue_dict(parsed) if parsed is not None else None
                            if raw_issue and str(raw_issue.get("status") or "").strip().lower() == "closed":
                                recovery_actions.append("verified_already_closed_after_retry")
                                return (proc, warnings, recovery_actions)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                raise RuntimeError(f"{action_label} failed: {err_text}")

            if kind == "merge_conflict_1105":
                layout = inspect_embeddeddolt_layout(root)
                state = probe_bd_dolt_state(root, timeout=min(timeout, 15.0))
                for w in state.get("warnings", []):
                    if w not in warnings:
                        warnings.append(w)
                if attempt >= max_retries:
                    raise RuntimeError(
                        _format_bd_failure(action_label, root, err_text, layout=layout, state=state)
                    )
                if state["conflicts"] == 0 and state["merging"]:
                    try:
                        c_proc = subprocess.run(
                            ["bd", "conflicts", "resolve", "--conclude"],
                            cwd=str(root),
                            capture_output=True,
                            text=True,
                            timeout=timeout,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        raise RuntimeError(
                            _format_bd_failure(action_label, root, f"{err_text}; conclude failed: {exc}", layout=layout, state=state)
                        ) from exc
                    _add_warnings(c_proc.stdout, c_proc.stderr)
                    if c_proc.returncode != 0:
                        c_err = (c_proc.stderr or c_proc.stdout or f"exit {c_proc.returncode}").strip()
                        raise RuntimeError(
                            _format_bd_failure(action_label, root, f"{err_text}; conclude failed: {c_err}", layout=layout, state=state)
                        )
                    recovery_actions.append("auto_conclude_clean_merge")
                    continue
                if state["conflicts"] == 0 and state["has_uncommitted"]:
                    try:
                        d_proc = subprocess.run(
                            ["bd", "dolt", "commit", "-m", "factory: commit pending beads working set"],
                            cwd=str(root),
                            capture_output=True,
                            text=True,
                            timeout=timeout,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        raise RuntimeError(
                            _format_bd_failure(action_label, root, f"{err_text}; dolt commit failed: {exc}", layout=layout, state=state)
                        ) from exc
                    _add_warnings(d_proc.stdout, d_proc.stderr)
                    d_combined = f"{d_proc.stderr or ''}\n{d_proc.stdout or ''}".lower()
                    if d_proc.returncode != 0 and "nothing to commit" not in d_combined:
                        d_err = (d_proc.stderr or d_proc.stdout or f"exit {d_proc.returncode}").strip()
                        raise RuntimeError(
                            _format_bd_failure(action_label, root, f"{err_text}; dolt commit failed: {d_err}", layout=layout, state=state)
                        )
                    recovery_actions.append("auto_commit_dirty_working_set")
                    continue
                if state["conflicts"] == 0:
                    sleeper(0.25 if attempt == 0 else 0.75)
                    recovery_actions.append("backoff_retry_1105")
                    continue
                if strategy in _VALID_CONFLICT_STRATEGIES:
                    rec = recover_beads_dolt(
                        root,
                        conflict_strategy=strategy,
                        quarantine_incomplete=False,
                        timeout=timeout,
                    )
                    for w in rec.get("warnings", []):
                        if w not in warnings:
                            warnings.append(w)
                    if not rec.get("ok"):
                        raise RuntimeError(
                            _format_bd_failure(
                                action_label,
                                root,
                                f"{err_text}; conflict resolution failed: {rec.get('error')}",
                                layout=layout,
                                state=state,
                            )
                        )
                    recovery_actions.append(f"resolved_conflicts_{strategy}")
                    continue
                raise RuntimeError(
                    _format_bd_failure(action_label, root, err_text, layout=layout, state=state)
                )

            if kind == "lock_busy" and attempt < max_retries:
                sleeper(0.25 if attempt == 0 else 0.75)
                recovery_actions.append("backoff_retry_lock_busy")
                continue

            layout = inspect_embeddeddolt_layout(root)
            if layout.get("incomplete_inactive_dirs") or layout.get("incomplete_active"):
                raise RuntimeError(_format_bd_failure(action_label, root, err_text, layout=layout))
            raise RuntimeError(f"{action_label} failed: {err_text}")

        raise RuntimeError(f"{action_label} failed after {max_retries + 1} attempts")
    finally:
        lock_cm.__exit__(None, None, None)


def _create_bead_with_meta(
    repo_root: str | Path,
    title: str,
    *,
    description: str = "",
    priority: int = 2,
    issue_type: str = "task",
    acceptance: str = "",
    labels: Iterable[str] = (),
    actor: str | None = None,
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[BeadIssue, list[str], list[str]]:
    """Create a new bead via `bd create --json` and return `(BeadIssue, warnings, recovery_actions)`."""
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

    proc, warnings, recovery_actions = _run_bd_mutation(
        repo_root,
        cmd,
        action_label="bd create",
        conflict_strategy=conflict_strategy,
        timeout=timeout,
        max_retries=max_retries,
        sleep_fn=sleep_fn,
    )

    parsed = _extract_json(proc.stdout)
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        parsed = parsed[0]

    if not isinstance(parsed, dict) or not parsed.get("id"):
        err = (proc.stderr or proc.stdout or "bd create did not return a JSON object with id").strip()
        raise RuntimeError(err)

    issue = _issue_from_dict(
        parsed,
        default_title=title,
        default_status="open",
        default_priority=priority,
        default_description=description,
        default_issue_type=issue_type,
    )
    return (issue, warnings, recovery_actions)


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
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> BeadIssue:
    """Create a new bead via `bd create --json` and return the created `BeadIssue`."""
    issue, _warnings, _recovery = _create_bead_with_meta(
        repo_root,
        title,
        description=description,
        priority=priority,
        issue_type=issue_type,
        acceptance=acceptance,
        labels=labels,
        actor=actor,
        timeout=timeout,
        conflict_strategy=conflict_strategy,
        max_retries=max_retries,
        sleep_fn=sleep_fn,
    )
    return issue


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


def list_dolt_remotes(
    repo_root: str | Path,
    *,
    timeout: float = 10.0,
    run_fn: Any = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """List configured Dolt remotes for `repo_root` via `bd dolt remote list --json`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_path = str(resolved)
    runner = run_fn or subprocess.run

    try:
        proc = runner(
            ["bd", "dolt", "remote", "list", "--json"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ([], str(exc))

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"bd dolt remote list exited with code {proc.returncode}").strip()
        return ([], err)

    parsed = _extract_json(proc.stdout or "")
    if parsed is None:
        if (proc.stdout or "").strip():
            return ([], "malformed JSON from bd dolt remote list")
        return ([], None)

    if isinstance(parsed, list):
        return ([item for item in parsed if isinstance(item, dict)], None)
    if isinstance(parsed, dict) and isinstance(parsed.get("remotes"), list):
        return ([item for item in parsed["remotes"] if isinstance(item, dict)], None)
    return ([], "unexpected JSON payload from bd dolt remote list")


def _is_missing_beads_db_error(err: str) -> bool:
    norm = (err or "").lower()
    return "no beads database found" in norm or "beads database not found" in norm


def is_missing_issue_error(err: str, issue_id: str = "") -> bool:
    norm = (err or "").strip().lower()
    if not norm or _is_missing_beads_db_error(norm):
        return False
    if "no issue found" in norm or "unknown issue" in norm:
        return True
    if "not found" not in norm and "does not exist" not in norm:
        return False
    norm_id = (issue_id or "").strip().lower()
    return ("issue" in norm) or ("bead" in norm) or (bool(norm_id) and norm_id in norm)


def _strip_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s[0] in ('"', "'"):
        quote = s[0]
        end = s.find(quote, 1)
        if end != -1:
            return s[1:end].strip()
        return s[1:].strip()
    hash_idx = s.find("#")
    if hash_idx != -1:
        s = s[:hash_idx]
    return s.strip()


def _read_beads_sync_remote(beads_dir: Path) -> str:
    config_path = beads_dir / "config.yaml"
    if not config_path.is_file():
        return ""
    try:
        content = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    in_sync_block = False
    sync_indent = 0
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if in_sync_block and indent <= sync_indent:
            in_sync_block = False
        if not in_sync_block:
            if stripped.startswith("sync.remote:"):
                return _strip_yaml_scalar(stripped.split(":", 1)[1])
            if stripped.startswith("sync:") and _strip_yaml_scalar(stripped.split(":", 1)[1]) == "":
                in_sync_block = True
                sync_indent = indent
        elif stripped.startswith("remote:"):
            return _strip_yaml_scalar(stripped.split(":", 1)[1])
    return ""


def _normalize_git_remote_for_ls_remote(remote: str) -> str:
    raw = (remote or "").strip()
    if not raw:
        return "origin"
    if raw.startswith("git+"):
        candidate = raw[4:].strip()
        if candidate.startswith(("ssh://", "https://", "http://", "file://", "git://")):
            return candidate
        return "origin"
    if raw.startswith(("ssh://", "https://", "http://", "file://", "git://", "/", "./", "../")):
        return raw
    if "@" in raw and ":" in raw and "://" not in raw:
        return raw
    if re.fullmatch(r"[A-Za-z0-9._-]+", raw):
        return raw
    return "origin"


def _resolve_bd_sync_state_dir() -> Path:
    candidates: list[Path] = []
    env_dir = os.environ.get("FACTORY_BEADS_SYNC_STATE_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    else:
        env_lock_dir = os.environ.get("FACTORY_BEADS_LOCK_DIR", "").strip()
        if env_lock_dir:
            candidates.append(Path(env_lock_dir).expanduser() / "sync-state")
        else:
            xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
            if xdg_state:
                candidates.append(Path(xdg_state).expanduser() / "factory" / "beads-sync-state")
            else:
                candidates.append(Path.home() / ".local" / "state" / "factory" / "beads-sync-state")
    candidates.append(Path(tempfile.gettempdir()) / f"factory-bd-sync-state-{os.getuid()}")
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            if os.access(candidate, os.W_OK | os.X_OK):
                return candidate
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _dolt_sync_state_path(repo_root: Path) -> Path:
    try:
        resolved = repo_root.resolve()
    except OSError:
        resolved = repo_root
    digest = hashlib.sha1(str(resolved).encode("utf-8", errors="replace")).hexdigest()[:16]
    return _resolve_bd_sync_state_dir() / f"bd-sync-{digest}.json"


def _remotes_signature(remotes: Sequence[Mapping[str, Any]]) -> str:
    pairs = sorted(
        (str(item.get("name") or ""), str(item.get("url") or ""))
        for item in remotes
        if isinstance(item, Mapping)
    )
    encoded = json.dumps(pairs, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha1(encoded).hexdigest()


def _resolve_beads_sync_pace_s(pace_s: float | None, *, mux_active: bool) -> float:
    if pace_s is not None:
        return max(0.0, float(pace_s))
    raw = os.environ.get("FACTORY_BEADS_SYNC_PACE_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_BEADS_SYNC_PACE_S if mux_active else DEFAULT_BEADS_SYNC_PACE_UNMUXED_S


def _run_with_extra_env(
    runner: Any,
    cmd: list[str],
    *,
    cwd: str,
    timeout: float,
    extra_env: Mapping[str, str] | None = None,
) -> Any:
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
        kwargs["env"] = env
    return runner(cmd, **kwargs)


def _read_bd_vc_status(
    repo_path: str | Path,
    *,
    timeout: float = 10.0,
    run_fn: Any = None,
) -> dict[str, Any]:
    runner = run_fn or subprocess.run
    try:
        proc = runner(
            ["bd", "--readonly", "vc", "status", "--json"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False}
    if proc.returncode != 0:
        return {"ok": False}
    parsed = _extract_json(proc.stdout or "")
    if not isinstance(parsed, dict):
        return {"ok": False}
    commit = str(parsed.get("commit") or "").strip()
    if not commit:
        return {"ok": False}
    branch = str(parsed.get("branch") or "").strip()
    has_uncommitted = any(bool(parsed.get(k)) for k in _VC_UNCOMMITTED_KEYS)
    merging = any(bool(parsed.get(k)) for k in _VC_MERGING_KEYS)
    return {
        "ok": True,
        "branch": branch,
        "commit": commit,
        "has_uncommitted": has_uncommitted,
        "merging": merging,
    }


def _load_dolt_sync_state(repo_root: Path) -> dict[str, Any] | None:
    path = _dolt_sync_state_path(repo_root)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    if not loaded.get("remote_sig") or not loaded.get("commit"):
        return None
    return loaded


def _save_dolt_sync_state(
    repo_root: Path,
    *,
    branch: str,
    remote_sig: str,
    commit: str,
) -> None:
    if not remote_sig or not commit:
        return
    path = _dolt_sync_state_path(repo_root)
    tmp_path = path.with_suffix(".json.tmp")
    payload = {
        "branch": branch,
        "remote_sig": remote_sig,
        "commit": commit,
        "updated_at": time.time(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _pull_output_indicates_merge(proc: Any) -> bool:
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    combined = f"{stdout}\n{stderr}".strip()
    if not combined:
        return False
    cleaned = _PULL_MERGE_STRIP_RE.sub("", combined)
    return bool(_PULL_MERGE_RE.search(cleaned))


def probe_remote_dolt_ref(
    repo_root: str | Path,
    *,
    timeout: float = 15.0,
    run_fn: Any = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check whether the repo's sync.remote (or origin) advertises `refs/dolt/data` via `git ls-remote`."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    beads_dir, _ = _resolve_beads_dir(resolved)
    raw_remote = _read_beads_sync_remote(beads_dir)
    target_remote = _normalize_git_remote_for_ls_remote(raw_remote)
    cmd = ["git", "ls-remote", target_remote, "refs/dolt/data"]
    runner = run_fn or subprocess.run
    try:
        proc = _run_with_extra_env(
            runner,
            cmd,
            cwd=str(resolved),
            timeout=timeout,
            extra_env=extra_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "has_dolt_ref": False,
            "remote": target_remote,
            "ref_sha": "",
            "cmd": cmd,
            "error": str(exc),
        }
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"git ls-remote exited with code {proc.returncode}").strip()
        return {
            "ok": False,
            "has_dolt_ref": False,
            "remote": target_remote,
            "ref_sha": "",
            "cmd": cmd,
            "error": err,
        }
    ref_sha = ""
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "refs/dolt/data":
            ref_sha = parts[0]
            break
    return {
        "ok": True,
        "has_dolt_ref": bool(ref_sha),
        "remote": target_remote,
        "ref_sha": ref_sha,
        "cmd": cmd,
        "error": None,
    }


def sync_local_repo_dolt(
    repo_root: str | Path,
    *,
    pull: bool = True,
    push: bool = True,
    dry_run: bool = False,
    strategy: str | None = None,
    bootstrap: bool = False,
    timeout: float = 30.0,
    run_fn: Any = None,
    extra_env: Mapping[str, str] | None = None,
    skip_noop_push: bool = True,
) -> dict[str, Any]:
    """Safely pull then push embedded Dolt beads for `repo_root` when a remote is configured."""
    root_path = Path(repo_root).expanduser()
    try:
        resolved = root_path.resolve()
    except OSError:
        resolved = root_path
    repo_path = str(resolved)
    repo_name = resolved.name or repo_path
    runner = run_fn or subprocess.run

    pull_cmd = ["bd", "dolt", "pull"]
    if strategy:
        pull_cmd.extend(["--strategy", strategy])
    push_cmd = ["bd", "dolt", "push", "--no-adopt"]

    remotes, remote_err = list_dolt_remotes(resolved, timeout=min(timeout, 10.0), run_fn=runner)
    if remote_err:
        if _is_missing_beads_db_error(remote_err):
            layout = inspect_embeddeddolt_layout(resolved)
            metadata_exists = (Path(layout["beads_dir"]) / "metadata.json").is_file()
            if layout["incomplete_active"]:
                return {
                    "repo": repo_name,
                    "repo_path": repo_path,
                    "ok": False,
                    "status": "error",
                    "remotes": [],
                    "actions": [],
                    "incomplete_active": True,
                    "error": remote_err,
                    "hint": "Active embedded Dolt DB is incomplete; run factory-ctl bead doctor / factory-ctl bead repair.",
                }
            eligible = (
                metadata_exists
                and not layout["active_database_healthy"]
                and not layout["incomplete_active"]
                and not any(d.get("healthy") for d in layout["databases"])
            )
            if eligible:
                if not (bootstrap and pull):
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": False,
                        "status": "error",
                        "remotes": [],
                        "actions": [],
                        "missing_local_db": True,
                        "error": remote_err,
                        "hint": "Local embedded Dolt DB missing; run factory-ctl fleet sync-beads --bootstrap --dry-run to probe remote refs/dolt/data.",
                    }
                probe = probe_remote_dolt_ref(
                    resolved,
                    timeout=min(timeout, 15.0),
                    run_fn=runner,
                    extra_env=extra_env,
                )
                if not probe["ok"]:
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": False,
                        "status": "error",
                        "remotes": [],
                        "git_remote": probe["remote"],
                        "remote_dolt_ref": "",
                        "actions": [
                            {
                                "action": "probe_remote_dolt_ref",
                                "cmd": probe["cmd"],
                                "ok": False,
                                "error": probe["error"],
                            }
                        ],
                        "error": probe["error"] or remote_err,
                    }
                if not probe["has_dolt_ref"]:
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": True,
                        "status": "skipped_no_remote_dolt_ref",
                        "remotes": [],
                        "git_remote": probe["remote"],
                        "remote_dolt_ref": "",
                        "actions": [
                            {
                                "action": "probe_remote_dolt_ref",
                                "cmd": probe["cmd"],
                                "ok": True,
                                "has_dolt_ref": False,
                            }
                        ],
                        "note": f"Remote {probe['remote']} has no refs/dolt/data; skipped without creating a local DB.",
                    }
                bootstrap_cmd = ["bd", "bootstrap", "--yes"]
                if dry_run:
                    planned: list[dict[str, Any]] = [
                        {
                            "action": "probe_remote_dolt_ref",
                            "cmd": probe["cmd"],
                            "ok": True,
                            "has_dolt_ref": True,
                            "ref_sha": probe["ref_sha"],
                        },
                        {"action": "bootstrap", "cmd": bootstrap_cmd, "status": "planned"},
                    ]
                    if pull:
                        planned.append({"action": "pull", "cmd": pull_cmd, "status": "planned"})
                    if push:
                        planned.append({"action": "push", "cmd": push_cmd, "status": "planned"})
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": True,
                        "status": "would_bootstrap",
                        "remotes": [],
                        "git_remote": probe["remote"],
                        "remote_dolt_ref": probe["ref_sha"],
                        "actions": planned,
                    }
                actions: list[dict[str, Any]] = [
                    {
                        "action": "probe_remote_dolt_ref",
                        "cmd": probe["cmd"],
                        "ok": True,
                        "has_dolt_ref": True,
                        "ref_sha": probe["ref_sha"],
                    }
                ]
                pushed = False
                try:
                    with _repo_bd_lock(resolved, timeout=timeout):
                        _tighten_repo_beads_dirs(resolved, actions, Path(layout["beads_dir"]))
                        try:
                            boot_proc = _run_with_extra_env(
                                runner,
                                bootstrap_cmd,
                                cwd=repo_path,
                                timeout=timeout,
                                extra_env=extra_env,
                            )
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            err = str(exc)
                            actions.append({"action": "bootstrap", "cmd": bootstrap_cmd, "ok": False, "error": err})
                            return {
                                "repo": repo_name,
                                "repo_path": repo_path,
                                "ok": False,
                                "status": "error",
                                "remotes": [],
                                "git_remote": probe["remote"],
                                "remote_dolt_ref": probe["ref_sha"],
                                "actions": actions,
                                "did_network_io": True,
                                "pushed": False,
                                "push_skipped_noop": False,
                                "error": err,
                            }
                        if boot_proc.returncode != 0:
                            err = (
                                boot_proc.stderr
                                or boot_proc.stdout
                                or f"bd bootstrap exited with code {boot_proc.returncode}"
                            ).strip()
                            actions.append({"action": "bootstrap", "cmd": bootstrap_cmd, "ok": False, "error": err})
                            return {
                                "repo": repo_name,
                                "repo_path": repo_path,
                                "ok": False,
                                "status": "error",
                                "remotes": [],
                                "git_remote": probe["remote"],
                                "remote_dolt_ref": probe["ref_sha"],
                                "actions": actions,
                                "did_network_io": True,
                                "pushed": False,
                                "push_skipped_noop": False,
                                "error": err,
                            }
                        actions.append({"action": "bootstrap", "cmd": bootstrap_cmd, "ok": True})
                        remotes, post_remote_err = list_dolt_remotes(
                            resolved,
                            timeout=min(timeout, 10.0),
                            run_fn=runner,
                        )
                        if post_remote_err:
                            return {
                                "repo": repo_name,
                                "repo_path": repo_path,
                                "ok": False,
                                "status": "error",
                                "bootstrapped": True,
                                "remotes": [],
                                "git_remote": probe["remote"],
                                "remote_dolt_ref": probe["ref_sha"],
                                "actions": actions,
                                "did_network_io": True,
                                "pushed": False,
                                "push_skipped_noop": False,
                                "error": post_remote_err,
                            }
                        if remotes:
                            post_steps: list[tuple[str, list[str]]] = []
                            if pull:
                                post_steps.append(("pull", pull_cmd))
                            if push:
                                post_steps.append(("push", push_cmd))
                            for action_name, cmd in post_steps:
                                try:
                                    proc = _run_with_extra_env(
                                        runner,
                                        cmd,
                                        cwd=repo_path,
                                        timeout=timeout,
                                        extra_env=extra_env,
                                    )
                                except (OSError, subprocess.TimeoutExpired) as exc:
                                    err = str(exc)
                                    actions.append({"action": action_name, "cmd": cmd, "ok": False, "error": err})
                                    return {
                                        "repo": repo_name,
                                        "repo_path": repo_path,
                                        "ok": False,
                                        "status": "error",
                                        "bootstrapped": True,
                                        "remotes": remotes,
                                        "git_remote": probe["remote"],
                                        "remote_dolt_ref": probe["ref_sha"],
                                        "actions": actions,
                                        "did_network_io": True,
                                        "pushed": pushed,
                                        "push_skipped_noop": False,
                                        "error": err,
                                    }
                                if proc.returncode != 0:
                                    err = (
                                        proc.stderr
                                        or proc.stdout
                                        or f"bd dolt {action_name} exited with code {proc.returncode}"
                                    ).strip()
                                    actions.append({"action": action_name, "cmd": cmd, "ok": False, "error": err})
                                    return {
                                        "repo": repo_name,
                                        "repo_path": repo_path,
                                        "ok": False,
                                        "status": "error",
                                        "bootstrapped": True,
                                        "remotes": remotes,
                                        "git_remote": probe["remote"],
                                        "remote_dolt_ref": probe["ref_sha"],
                                        "actions": actions,
                                        "did_network_io": True,
                                        "pushed": pushed,
                                        "push_skipped_noop": False,
                                        "error": err,
                                    }
                                actions.append({"action": action_name, "cmd": cmd, "ok": True})
                                if action_name == "push":
                                    pushed = True
                            if pushed and skip_noop_push:
                                vc_post = _read_bd_vc_status(
                                    resolved,
                                    timeout=min(timeout, 10.0),
                                    run_fn=runner,
                                )
                                if (
                                    vc_post["ok"]
                                    and not vc_post["has_uncommitted"]
                                    and not vc_post["merging"]
                                ):
                                    _save_dolt_sync_state(
                                        resolved,
                                        branch=vc_post["branch"],
                                        remote_sig=_remotes_signature(remotes),
                                        commit=vc_post["commit"],
                                    )
                except OSError as exc:
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": False,
                        "status": "error",
                        "remotes": [],
                        "git_remote": probe["remote"],
                        "remote_dolt_ref": probe["ref_sha"],
                        "actions": actions,
                        "did_network_io": True,
                        "pushed": False,
                        "push_skipped_noop": False,
                        "error": str(exc),
                    }
                return {
                    "repo": repo_name,
                    "repo_path": repo_path,
                    "ok": True,
                    "status": "bootstrapped",
                    "bootstrapped": True,
                    "git_remote": probe["remote"],
                    "remote_dolt_ref": probe["ref_sha"],
                    "remotes": remotes,
                    "actions": actions,
                    "did_network_io": True,
                    "pushed": pushed,
                    "push_skipped_noop": False,
                }
        return {
            "repo": repo_name,
            "repo_path": repo_path,
            "ok": False,
            "status": "error",
            "remotes": [],
            "actions": [],
            "error": remote_err,
        }
    if not remotes:
        return {
            "repo": repo_name,
            "repo_path": repo_path,
            "ok": True,
            "status": "skipped_no_remote",
            "remotes": [],
            "actions": [],
        }

    if dry_run:
        planned: list[dict[str, Any]] = []
        if pull:
            planned.append({"action": "pull", "cmd": pull_cmd, "status": "planned"})
        if push:
            planned.append({"action": "push", "cmd": push_cmd, "status": "planned"})
        return {
            "repo": repo_name,
            "repo_path": repo_path,
            "ok": True,
            "status": "would_sync",
            "remotes": remotes,
            "actions": planned,
        }

    actions: list[dict[str, Any]] = []
    remote_sig = _remotes_signature(remotes)
    pushed = False
    push_skipped_noop = False
    did_network_io = False

    try:
        with _repo_bd_lock(resolved, timeout=timeout):
            resolved_beads_dir, _ = _resolve_beads_dir(resolved)
            _tighten_repo_beads_dirs(resolved, actions, resolved_beads_dir)
            saved_state = _load_dolt_sync_state(resolved) if skip_noop_push else None
            state_matches_remote = bool(
                saved_state and saved_state.get("remote_sig") == remote_sig
            )
            vc_pre: dict[str, Any] | None = None
            if skip_noop_push and state_matches_remote:
                vc_pre = _read_bd_vc_status(
                    resolved,
                    timeout=min(timeout, 10.0),
                    run_fn=runner,
                )

            pull_proc: Any = None
            if pull:
                did_network_io = True
                try:
                    pull_proc = _run_with_extra_env(
                        runner,
                        pull_cmd,
                        cwd=repo_path,
                        timeout=timeout,
                        extra_env=extra_env,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    err = str(exc)
                    actions.append({"action": "pull", "cmd": pull_cmd, "ok": False, "error": err})
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": False,
                        "status": "error",
                        "remotes": remotes,
                        "actions": actions,
                        "did_network_io": did_network_io,
                        "pushed": False,
                        "push_skipped_noop": False,
                        "error": err,
                    }
                if pull_proc.returncode != 0:
                    err = (pull_proc.stderr or pull_proc.stdout or f"bd dolt pull exited with code {pull_proc.returncode}").strip()
                    actions.append({"action": "pull", "cmd": pull_cmd, "ok": False, "error": err})
                    return {
                        "repo": repo_name,
                        "repo_path": repo_path,
                        "ok": False,
                        "status": "error",
                        "remotes": remotes,
                        "actions": actions,
                        "did_network_io": did_network_io,
                        "pushed": False,
                        "push_skipped_noop": False,
                        "error": err,
                    }
                actions.append({"action": "pull", "cmd": pull_cmd, "ok": True})

            pre_matches = bool(
                skip_noop_push
                and state_matches_remote
                and saved_state is not None
                and vc_pre is not None
                and vc_pre.get("ok")
                and vc_pre.get("branch") == saved_state.get("branch")
                and vc_pre.get("commit") == saved_state.get("commit")
                and not vc_pre.get("has_uncommitted")
                and not vc_pre.get("merging")
            )

            if push:
                can_skip_push = False
                vc_post_skip: dict[str, Any] | None = None
                if pre_matches:
                    if pull:
                        vc_post_skip = _read_bd_vc_status(
                            resolved,
                            timeout=min(timeout, 10.0),
                            run_fn=runner,
                        )
                        can_skip_push = bool(
                            vc_post_skip.get("ok")
                            and saved_state is not None
                            and vc_post_skip.get("branch") == saved_state.get("branch")
                            and not vc_post_skip.get("has_uncommitted")
                            and not vc_post_skip.get("merging")
                            and not _pull_output_indicates_merge(pull_proc)
                        )
                    else:
                        can_skip_push = True

                if can_skip_push:
                    push_skipped_noop = True
                    actions.append(
                        {
                            "action": "push",
                            "cmd": push_cmd,
                            "ok": True,
                            "skipped": True,
                            "reason": "no_unpushed_commits",
                        }
                    )
                    state_vc = vc_post_skip if vc_post_skip is not None else vc_pre
                    if state_vc and state_vc.get("ok"):
                        _save_dolt_sync_state(
                            resolved,
                            branch=state_vc["branch"],
                            remote_sig=remote_sig,
                            commit=state_vc["commit"],
                        )
                else:
                    did_network_io = True
                    try:
                        push_proc = _run_with_extra_env(
                            runner,
                            push_cmd,
                            cwd=repo_path,
                            timeout=timeout,
                            extra_env=extra_env,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        err = str(exc)
                        actions.append({"action": "push", "cmd": push_cmd, "ok": False, "error": err})
                        return {
                            "repo": repo_name,
                            "repo_path": repo_path,
                            "ok": False,
                            "status": "error",
                            "remotes": remotes,
                            "actions": actions,
                            "did_network_io": did_network_io,
                            "pushed": False,
                            "push_skipped_noop": False,
                            "error": err,
                        }
                    if push_proc.returncode != 0:
                        err = (push_proc.stderr or push_proc.stdout or f"bd dolt push exited with code {push_proc.returncode}").strip()
                        actions.append({"action": "push", "cmd": push_cmd, "ok": False, "error": err})
                        return {
                            "repo": repo_name,
                            "repo_path": repo_path,
                            "ok": False,
                            "status": "error",
                            "remotes": remotes,
                            "actions": actions,
                            "did_network_io": did_network_io,
                            "pushed": False,
                            "push_skipped_noop": False,
                            "error": err,
                        }
                    actions.append({"action": "push", "cmd": push_cmd, "ok": True})
                    pushed = True
                    if skip_noop_push:
                        vc_post = _read_bd_vc_status(
                            resolved,
                            timeout=min(timeout, 10.0),
                            run_fn=runner,
                        )
                        if (
                            vc_post["ok"]
                            and not vc_post["has_uncommitted"]
                            and not vc_post["merging"]
                        ):
                            _save_dolt_sync_state(
                                resolved,
                                branch=vc_post["branch"],
                                remote_sig=remote_sig,
                                commit=vc_post["commit"],
                            )
            elif pull and pre_matches and not _pull_output_indicates_merge(pull_proc):
                vc_post = _read_bd_vc_status(
                    resolved,
                    timeout=min(timeout, 10.0),
                    run_fn=runner,
                )
                if (
                    vc_post["ok"]
                    and not vc_post["has_uncommitted"]
                    and not vc_post["merging"]
                ):
                    _save_dolt_sync_state(
                        resolved,
                        branch=vc_post["branch"],
                        remote_sig=remote_sig,
                        commit=vc_post["commit"],
                    )
    except OSError as exc:
        return {
            "repo": repo_name,
            "repo_path": repo_path,
            "ok": False,
            "status": "error",
            "remotes": remotes,
            "actions": actions,
            "did_network_io": did_network_io,
            "pushed": pushed,
            "push_skipped_noop": push_skipped_noop,
            "error": str(exc),
        }

    return {
        "repo": repo_name,
        "repo_path": repo_path,
        "ok": True,
        "status": "synced",
        "remotes": remotes,
        "actions": actions,
        "did_network_io": did_network_io,
        "pushed": pushed,
        "push_skipped_noop": push_skipped_noop,
    }


def sync_local_beads_repos(
    repos: Iterable[str | Path],
    *,
    pull: bool = True,
    push: bool = True,
    dry_run: bool = False,
    strategy: str | None = None,
    bootstrap: bool = False,
    repo_filter: Sequence[str] = (),
    timeout: float = 30.0,
    run_fn: Any = None,
    skip_noop_push: bool = True,
    pace_s: float | None = None,
    use_ssh_mux: bool | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run `sync_local_repo_dolt` across unique discovered repos, returning a summary dict."""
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

    filters = {f.strip() for f in repo_filter if f and f.strip()}
    if filters:
        filtered: list[Path] = []
        for path in unique_repos:
            canon = canonical_repo_name(path.name, str(path))
            if canon in filters or path.name in filters or str(path) in filters:
                filtered.append(path)
        unique_repos = filtered

    results: list[dict[str, Any]] = []
    pushed_repos: list[str] = []
    synced = 0
    would_sync = 0
    pushed = 0
    push_skipped_noop = 0
    bootstrapped = 0
    would_bootstrap = 0
    skipped_no_remote = 0
    skipped_no_remote_dolt_ref = 0
    failed = 0
    ssh_mux_active = False

    use_mux_ctx = bool(not dry_run and (pull or push) and unique_repos)
    connect_timeout_s = int(max(5, min(timeout, 30)))

    def _run_loop(extra_env: Mapping[str, str] | None, eff_pace_s: float) -> None:
        nonlocal synced, would_sync, pushed, push_skipped_noop
        nonlocal bootstrapped, would_bootstrap, skipped_no_remote
        nonlocal skipped_no_remote_dolt_ref, failed
        pending_pace = False
        for path in unique_repos:
            if not dry_run and pending_pace and eff_pace_s > 0.0:
                sleep_fn(eff_pace_s)
                pending_pace = False
            res = sync_local_repo_dolt(
                path,
                pull=pull,
                push=push,
                dry_run=dry_run,
                strategy=strategy,
                bootstrap=bootstrap,
                timeout=timeout,
                run_fn=run_fn,
                extra_env=extra_env,
                skip_noop_push=skip_noop_push,
            )
            results.append(res)
            status = res.get("status")
            if res.get("pushed") or res.get("bootstrapped"):
                canon = canonical_repo_name(str(res.get("repo") or path.name), str(path))
                if canon:
                    pushed_repos.append(canon)
            if res.get("pushed"):
                pushed += 1
            if res.get("push_skipped_noop"):
                push_skipped_noop += 1
            if not res.get("ok"):
                failed += 1
            elif status == "skipped_no_remote":
                skipped_no_remote += 1
            elif status == "skipped_no_remote_dolt_ref":
                skipped_no_remote_dolt_ref += 1
            elif status == "would_sync":
                would_sync += 1
            elif status == "would_bootstrap":
                would_bootstrap += 1
            elif status == "bootstrapped":
                bootstrapped += 1
            elif status == "synced":
                synced += 1
            did_net = bool(res.get("did_network_io"))
            if not did_net:
                for act in res.get("actions") or ():
                    if (
                        isinstance(act, Mapping)
                        and not act.get("skipped")
                        and act.get("action") in ("pull", "push", "bootstrap", "probe_remote_dolt_ref")
                    ):
                        did_net = True
                        break
            if did_net:
                pending_pace = True

    if use_mux_ctx:
        with ScopedSshMux(
            enabled=use_ssh_mux,
            connect_timeout_s=connect_timeout_s,
        ) as mux:
            ssh_mux_active = bool(mux.active)
            eff_pace_s = _resolve_beads_sync_pace_s(pace_s, mux_active=mux.active)
            _run_loop(mux.env_overlay() or None, eff_pace_s)
    else:
        _run_loop(None, 0.0)

    return {
        "dry_run": dry_run,
        "repos": results,
        "synced": synced,
        "would_sync": would_sync,
        "pushed": pushed,
        "push_skipped_noop": push_skipped_noop,
        "pushed_repos": pushed_repos,
        "ssh_mux_active": ssh_mux_active,
        "bootstrapped": bootstrapped,
        "would_bootstrap": would_bootstrap,
        "skipped_no_remote": skipped_no_remote,
        "skipped_no_remote_dolt_ref": skipped_no_remote_dolt_ref,
        "failed": failed,
    }


def _best_effort_bd_dolt_push(repo_path: Path, *, timeout: float = 30.0) -> bool:
    try:
        with _repo_bd_lock(repo_path, timeout=timeout):
            proc = subprocess.run(
                ["bd", "dolt", "push", "--no-adopt"],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                return False
            remotes, remote_err = list_dolt_remotes(repo_path, timeout=min(timeout, 10.0))
            if not remote_err and remotes:
                vc_post = _read_bd_vc_status(repo_path, timeout=min(timeout, 10.0))
                if (
                    vc_post["ok"]
                    and not vc_post["has_uncommitted"]
                    and not vc_post["merging"]
                ):
                    _save_dolt_sync_state(
                        repo_path,
                        branch=vc_post["branch"],
                        remote_sig=_remotes_signature(remotes),
                        commit=vc_post["commit"],
                    )
            return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def inspect_bead_context(
    repo_path: str | Path,
    issue_id: str,
    *,
    grep_term: str = "",
    path_filter: str = "",
    git_log_limit: int = 15,
    timeout: float = 30.0,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Read-only inspection bundle for proactive subagents verifying a bead against repo reality."""
    root = Path(repo_path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository path not found: {root}")

    bead_raw: dict[str, Any] = {}
    bead_error = ""
    bead_error_kind = ""
    bead_warnings: list[str] = []
    timed_out = False
    try:
        proc = _run_bd_readonly(
            root,
            ["show", issue_id, "--json"],
            timeout=timeout,
            max_lock_retries=1,
            sleep_fn=sleep_fn,
        )
        bead_warnings = extract_bd_warnings(proc.stdout, proc.stderr)
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = _extract_json(proc.stdout)
            extracted = _extract_single_issue_dict(parsed) if parsed is not None else None
            if extracted is not None:
                bead_raw = extracted
            else:
                bead_error = f"issue {issue_id} not found or malformed JSON from bd show"
        else:
            bead_error = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        bead_error = str(exc)
    except (OSError, ValueError) as exc:
        bead_error = str(exc)

    if bead_error:
        bead_error_kind = classify_bd_error(bead_error, timed_out=timed_out)

    recent_commits: list[str] = []
    path_commits: list[str] = []
    path_entries: list[str] = []
    git_branch = ""
    cleaned_path = (path_filter or "").strip().lstrip("/")
    try:
        br = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if br.returncode == 0:
            git_branch = br.stdout.strip()
        gl = subprocess.run(
            ["git", "-C", str(root), "log", f"-n{max(1, min(int(git_log_limit), 50))}", "--oneline"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if gl.returncode == 0:
            recent_commits = [ln for ln in gl.stdout.splitlines() if ln.strip()]
        if cleaned_path and ".." not in Path(cleaned_path).parts:
            pgl = subprocess.run(
                ["git", "-C", str(root), "log", "-n10", "--oneline", "--", cleaned_path],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if pgl.returncode == 0:
                path_commits = [ln for ln in pgl.stdout.splitlines() if ln.strip()]
            target_p = (root / cleaned_path).resolve()
            if target_p.is_relative_to(root) and target_p.is_dir():
                path_entries = sorted(entry.name + ("/" if entry.is_dir() else "") for entry in target_p.iterdir())[:80]
    except (OSError, subprocess.TimeoutExpired):
        pass

    similar_open: list[dict[str, Any]] = []
    target_title = str(bead_raw.get("title") or "").strip().lower()
    if target_title:
        target_tokens = {tok for tok in target_title.replace("/", " ").replace(":", " ").replace("(", " ").replace(")", " ").split() if len(tok) >= 4}
        open_issues, _err = list_open_beads(root, timeout=timeout)
        for other in open_issues:
            if other.id == issue_id:
                continue
            other_title = other.title.strip().lower()
            if other_title == target_title:
                similar_open.append({"id": other.id, "title": other.title, "priority": other.priority, "exact_title": True})
                continue
            if target_tokens:
                other_tokens = {tok for tok in other_title.replace("/", " ").replace(":", " ").replace("(", " ").replace(")", " ").split() if len(tok) >= 4}
                overlap = len(target_tokens & other_tokens)
                if overlap >= max(3, int(len(target_tokens) * 0.6)):
                    similar_open.append({"id": other.id, "title": other.title, "priority": other.priority, "exact_title": False})
        similar_open = similar_open[:10]

    grep_matches: list[str] = []
    if grep_term.strip():
        rg_bin = shutil.which("rg")
        cmd = [rg_bin, "-n", "--max-count", "5", "--no-heading", grep_term.strip(), "."] if rg_bin else ["git", "-C", str(root), "grep", "-n", grep_term.strip()]
        try:
            gp = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if gp.returncode == 0:
                grep_matches = [ln[:240] for ln in gp.stdout.splitlines()[:40]]
        except (OSError, subprocess.TimeoutExpired):
            pass

    dolt_diagnostics = inspect_embeddeddolt_layout(root)

    return {
        "repo": root.name,
        "repo_path": str(root),
        "issue_id": issue_id,
        "bead": bead_raw,
        "bead_error": bead_error,
        "bead_error_kind": bead_error_kind,
        "bead_warnings": bead_warnings,
        "dolt_diagnostics": dolt_diagnostics,
        "git_branch": git_branch,
        "recent_commits": recent_commits,
        "path_filter": cleaned_path,
        "path_commits": path_commits,
        "path_entries": path_entries,
        "similar_open_beads": similar_open,
        "grep_matches": grep_matches,
    }


def close_bead(
    repo_path: str | Path,
    issue_id: str,
    *,
    reason: str,
    push_dolt: bool = True,
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Close a bead with an explicit verified reason, Error 1105 recovery, and best-effort Dolt push."""
    root = Path(repo_path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository path not found: {root}")
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise ValueError("close_bead requires a non-empty --reason")
    _proc, warnings, recovery_actions = _run_bd_mutation(
        root,
        ["bd", "close", issue_id, "--reason", cleaned_reason],
        action_label=f"bd close {issue_id}",
        issue_id=issue_id,
        conflict_strategy=conflict_strategy,
        timeout=timeout,
        max_retries=max_retries,
        sleep_fn=sleep_fn,
        allow_already_closed_on_retry=True,
    )
    dolt_pushed = _best_effort_bd_dolt_push(root, timeout=timeout) if push_dolt else False
    return {
        "ok": True,
        "repo": root.name,
        "repo_path": str(root),
        "issue_id": issue_id,
        "reason": cleaned_reason,
        "dolt_pushed": dolt_pushed,
        "warnings": warnings,
        "recovery_actions": recovery_actions,
    }


def label_bead(
    repo_path: str | Path,
    issue_id: str,
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
    push_dolt: bool = True,
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Add or remove labels on a bead under lock and best-effort push Dolt state."""
    root = Path(repo_path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository path not found: {root}")
    _validate_conflict_strategy(conflict_strategy)
    added: list[str] = []
    removed: list[str] = []
    warnings: list[str] = []
    recovery_actions: list[str] = []

    def _merge_meta(w_list: list[str], r_list: list[str]) -> None:
        for w in w_list:
            if w not in warnings:
                warnings.append(w)
        recovery_actions.extend(r_list)

    for raw_lbl in add:
        lbl = str(raw_lbl or "").strip()
        if not lbl:
            continue
        _proc, w_list, r_list = _run_bd_mutation(
            root,
            ["bd", "label", "add", issue_id, lbl],
            action_label=f"bd label add {issue_id} {lbl}",
            issue_id=issue_id,
            conflict_strategy=conflict_strategy,
            timeout=timeout,
            max_retries=max_retries,
            sleep_fn=sleep_fn,
        )
        _merge_meta(w_list, r_list)
        added.append(lbl)
    for raw_lbl in remove:
        lbl = str(raw_lbl or "").strip()
        if not lbl:
            continue
        _proc, w_list, r_list = _run_bd_mutation(
            root,
            ["bd", "label", "remove", issue_id, lbl],
            action_label=f"bd label remove {issue_id} {lbl}",
            issue_id=issue_id,
            conflict_strategy=conflict_strategy,
            timeout=timeout,
            max_retries=max_retries,
            sleep_fn=sleep_fn,
        )
        _merge_meta(w_list, r_list)
        removed.append(lbl)
    dolt_pushed = _best_effort_bd_dolt_push(root, timeout=timeout) if (push_dolt and (added or removed)) else False
    return {
        "ok": True,
        "repo": root.name,
        "repo_path": str(root),
        "issue_id": issue_id,
        "added": added,
        "removed": removed,
        "dolt_pushed": dolt_pushed,
        "warnings": warnings,
        "recovery_actions": recovery_actions,
    }


def add_bead_dependency(
    repo_root: str | Path,
    issue_id: str,
    depends_on_id: str,
    *,
    dep_type: str = "blocks",
    actor: str | None = None,
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Add a typed dependency edge via `bd dep add`, treating identical existing edges idempotently."""
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository path not found: {root}")
    clean_issue = str(issue_id or "").strip()
    clean_depends = str(depends_on_id or "").strip()
    clean_type = str(dep_type or "").strip().lower()
    if not clean_issue:
        raise ValueError("add_bead_dependency requires a non-empty issue_id")
    if not clean_depends:
        raise ValueError("add_bead_dependency requires a non-empty depends_on_id")
    if clean_issue == clean_depends:
        raise ValueError(f"add_bead_dependency cannot link issue to itself: {clean_issue}")
    if not clean_type:
        raise ValueError("add_bead_dependency requires a non-empty dep_type")
    cmd = ["bd", "dep", "add", clean_issue, clean_depends, "-t", clean_type, "--quiet", "--json"]
    clean_actor = str(actor or "").strip()
    if clean_actor:
        cmd.extend(["--actor", clean_actor])
    try:
        _proc, warnings, recovery_actions = _run_bd_mutation(
            root,
            cmd,
            action_label=f"bd dep add {clean_issue} {clean_depends}",
            issue_id=clean_issue,
            conflict_strategy=conflict_strategy,
            timeout=timeout,
            max_retries=max_retries,
            sleep_fn=sleep_fn,
        )
    except RuntimeError as exc:
        err_low = str(exc).lower()
        if "already exists" in err_low or "already has" in err_low or "duplicate" in err_low:
            return {
                "ok": True,
                "already_exists": True,
                "repo": root.name,
                "repo_path": str(root),
                "issue_id": clean_issue,
                "depends_on_id": clean_depends,
                "dep_type": clean_type,
                "warnings": [],
                "recovery_actions": ["already_exists"],
            }
        raise
    return {
        "ok": True,
        "already_exists": False,
        "repo": root.name,
        "repo_path": str(root),
        "issue_id": clean_issue,
        "depends_on_id": clean_depends,
        "dep_type": clean_type,
        "warnings": warnings,
        "recovery_actions": recovery_actions,
    }


def file_bead(
    repo_path: str | Path,
    title: str,
    *,
    description: str = "",
    acceptance: str = "",
    priority: int = 2,
    issue_type: str = "bug",
    labels: Iterable[str] = (),
    push_dolt: bool = True,
    timeout: float = 30.0,
    conflict_strategy: str | None = None,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Create a bead via `create_bead` with Error 1105 recovery and best-effort Dolt push."""
    root = Path(repo_path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository path not found: {root}")
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise ValueError("file_bead requires a non-empty --title")
    cleaned_labels = list(dict.fromkeys(str(lbl or "").strip() for lbl in labels if str(lbl or "").strip()))
    created, warnings, recovery_actions = _create_bead_with_meta(
        root,
        cleaned_title,
        description=description,
        priority=int(priority),
        issue_type=(issue_type or "bug").strip() or "bug",
        acceptance=acceptance,
        labels=cleaned_labels,
        timeout=timeout,
        conflict_strategy=conflict_strategy,
        max_retries=max_retries,
        sleep_fn=sleep_fn,
    )
    dolt_pushed = _best_effort_bd_dolt_push(root, timeout=timeout) if push_dolt else False
    return {
        "ok": True,
        "repo": root.name,
        "repo_path": str(root),
        "issue_id": created.id,
        "title": created.title,
        "status": created.status,
        "priority": created.priority,
        "issue_type": created.issue_type,
        "labels": cleaned_labels,
        "dolt_pushed": dolt_pushed,
        "warnings": warnings,
        "recovery_actions": recovery_actions,
    }


_TITLE_NOISE_TOKENS: frozenset[str] = frozenset({"available", "new", "release", "line", "update"})
_SEMANTIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "kube",
        "alert",
        "alerts",
        "update",
        "updated",
        "available",
        "release",
        "line",
        "check",
        "checks",
        "failed",
        "failing",
        "error",
        "warning",
        "critical",
        "info",
        "cluster",
        "monitoring",
        "namespace",
        "default",
        "proactive",
        "factory",
        "renovate",
        "chore",
        "deps",
        "docker",
        "digest",
        "bump",
        "from",
        "with",
        "this",
        "that",
        "into",
        "high",
        "full",
        "usage",
        "pending",
        "archlinux",
        "bay",
        "vas",
        "claw",
        "prod",
        "main",
        "master",
        "bead",
        "issue",
        "decision",
        "needed",
        "operator",
    }
)
_HOST_PREFIX_RE = re.compile(r"^\s*\[(?:archlinux|bay-claw|asus-nix|proactive)\]\s*", re.IGNORECASE)


def normalize_issue_title_key(title: str) -> str:
    """Normalize an issue/alert title for deterministic duplicate grouping."""
    cleaned = _HOST_PREFIX_RE.sub("", str(title or "").strip()).lower()
    cleaned = cleaned.replace("→", " ").replace("->", " ")
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", cleaned) if tok]
    filtered = [tok for tok in tokens if tok not in _TITLE_NOISE_TOKENS]
    return " ".join(filtered or tokens)


def extract_semantic_tokens(text: str) -> set[str]:
    """Extract meaningful domain/resource tokens for semantic duplicate candidate pre-filtering."""
    raw = str(text or "").lower().replace("→", " ").replace("->", " ")
    tokens = re.split(r"[^a-z0-9]+", raw)
    return {
        tok
        for tok in tokens
        if len(tok) >= 4 and not tok.isdigit() and tok not in _SEMANTIC_STOPWORDS
    }


def select_semantic_dedupe_candidates(
    incoming_text: str,
    pool: Iterable[tuple[str, str, str]],
    *,
    exclude_ids: set[str] | frozenset[str] = frozenset(),
    max_candidates: int = 5,
) -> dict[str, dict[str, str]]:
    """Pre-filter same-repo open items by meaningful token overlap for Jev Gate 11."""
    inc_tokens = extract_semantic_tokens(incoming_text)
    if not inc_tokens or max_candidates <= 0:
        return {}
    scored: list[tuple[int, int, str, str, str]] = []
    for cid, ctitle, csummary in pool:
        if not cid or cid in exclude_ids:
            continue
        ctoks = extract_semantic_tokens(f"{ctitle} {csummary}")
        overlap = len(inc_tokens & ctoks)
        if overlap <= 0:
            continue
        title_overlap = len(inc_tokens & extract_semantic_tokens(ctitle))
        scored.append((overlap, title_overlap, cid, ctitle, csummary))
    scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
    out: dict[str, dict[str, str]] = {}
    for _ov, _tov, cid, ctitle, csummary in scored[:max_candidates]:
        out[cid] = {"title": ctitle[:180], "summary": csummary[:240]}
    return out
