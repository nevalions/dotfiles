"""OSC 7577 Program Resume Protocol and agy session helpers for Factory."""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Sequence

_PRESENCE_LOCK_RE = re.compile(r"/presence/([^/]+)\.lock$")
_CONV_DB_RE = re.compile(r"/conversations/([^/]+)\.db$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")
_SESSION_FLAGS = ("--resume", "-r", "--conversation")
_STRIP_BOOL_FLAGS = frozenset({"-c", "--continue", "--new-project", "--server", "--hub"})
_STRIP_VALUE_FLAGS = frozenset({"-r", "--resume", "--conversation", "--hub-port"})
_STRIP_PROMPT_VALUE_FLAGS = frozenset({"-i", "--prompt-interactive"})
_MODEL_EFFORT_SUFFIXES = ("-none", "-low", "-medium", "-high", "-xhigh", "-max")
_FIXED_EFFORT_MODELS = frozenset({"gemini-pro-orchestrator", "gemini-pro-orchestrator-neon"})


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_valid_agy_session_id(session_id: str | None) -> bool:
    """Return True if session_id is a safe, well-formed agy conversation ID."""
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id.strip()))


def build_osc7577_report(
    pid: int,
    argv: Sequence[str],
    token: str,
    *,
    cwd: str | None = None,
    timestamp: int | None = None,
) -> str:
    """Build an OSC 7577 report sequence for herdr-core."""
    if pid <= 0:
        raise ValueError("pid must be positive")
    if not token:
        raise ValueError("token must be non-empty")
    if not argv:
        raise ValueError("argv must be non-empty")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    encoded_argv = ",".join(base64.b64encode(str(arg).encode("utf-8")).decode("ascii") for arg in argv)
    parts = [f"pid={int(pid)}", f"time={ts}", f"argv={encoded_argv}"]
    if cwd:
        encoded_cwd = base64.b64encode(cwd.encode("utf-8")).decode("ascii")
        parts.append(f"cwd={encoded_cwd}")
    body = ":".join(parts)
    mac = _sha256_hex(f"{body}:{token}")
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def build_osc7577_clear(
    pid: int,
    token: str,
    *,
    timestamp: int | None = None,
) -> str:
    """Build an OSC 7577 clear sequence for herdr-core."""
    if pid <= 0:
        raise ValueError("pid must be positive")
    if not token:
        raise ValueError("token must be non-empty")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    body = f"pid={int(pid)}:time={ts}:clear"
    mac = _sha256_hex(f"{body}:{token}")
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def emit_self_resume(
    argv: Sequence[str],
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stream: Any = None,
) -> bool:
    """Emit an OSC 7577 resume report for the current process."""
    try:
        env_map = os.environ if env is None else env
        token = env_map.get("OSC7577_TOKEN")
        if not token or not argv:
            return False
        seq = build_osc7577_report(os.getpid(), argv, token, cwd=cwd)
        if stream is None:
            target = sys.stdout
            if not getattr(target, "isatty", lambda: False)():
                return False
        else:
            target = stream
        target.write(seq)
        target.flush()
        return True
    except Exception:
        return False


def clear_self_resume(
    *,
    env: Mapping[str, str] | None = None,
    stream: Any = None,
) -> bool:
    """Emit an OSC 7577 clear sequence for the current process on clean exit."""
    try:
        env_map = os.environ if env is None else env
        token = env_map.get("OSC7577_TOKEN")
        if not token:
            return False
        seq = build_osc7577_clear(os.getpid(), token)
        if stream is None:
            target = sys.stdout
            if not getattr(target, "isatty", lambda: False)():
                return False
        else:
            target = stream
        target.write(seq)
        target.flush()
        return True
    except Exception:
        return False


def _extract_session_from_cmdline(cmdline: Sequence[str]) -> str | None:
    args = list(cmdline[1:]) if len(cmdline) > 1 else []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        for flag in _SESSION_FLAGS:
            if arg == flag and idx + 1 < len(args):
                candidate = args[idx + 1].strip()
                if is_valid_agy_session_id(candidate):
                    return candidate
                idx += 1
                break
            prefix = f"{flag}="
            if arg.startswith(prefix):
                candidate = arg[len(prefix) :].strip()
                if is_valid_agy_session_id(candidate):
                    return candidate
                break
        idx += 1
    return None


def discover_agy_session_for_pid(pid: int, *, proc_root: Path = Path("/proc")) -> str | None:
    """Discover the active agy conversation/session ID for a local PID."""
    if pid <= 0:
        return None
    pid_dir = proc_root / str(int(pid))
    if not pid_dir.is_dir():
        return None

    presence_sessions: list[str] = []
    conv_sessions: list[str] = []
    fd_dir = pid_dir / "fd"
    if fd_dir.is_dir():
        try:
            fd_entries = sorted(
                fd_dir.iterdir(),
                key=lambda p: (int(p.name) if p.name.isdigit() else 999999, p.name),
            )
        except OSError:
            fd_entries = []
        for fd_entry in fd_entries:
            try:
                target = os.readlink(fd_entry)
            except OSError:
                continue
            lock_match = _PRESENCE_LOCK_RE.search(target)
            if lock_match and is_valid_agy_session_id(lock_match.group(1)):
                presence_sessions.append(lock_match.group(1))
            db_match = _CONV_DB_RE.search(target)
            if db_match and is_valid_agy_session_id(db_match.group(1)):
                conv_sessions.append(db_match.group(1))

    if presence_sessions:
        return presence_sessions[0]
    if conv_sessions:
        return conv_sessions[0]

    try:
        raw = (pid_dir / "cmdline").read_bytes()
        cmdline = [part for part in raw.decode("utf-8", errors="replace").split("\x00") if part]
    except OSError:
        cmdline = []
    return _extract_session_from_cmdline(cmdline)


def agy_conversation_exists(session_id: str, *, agy_home: Path | None = None) -> bool:
    """Return True if the agy conversation DB, presence lock, or brain dir exists locally."""
    if not is_valid_agy_session_id(session_id):
        return False
    sid = str(session_id).strip()
    base = agy_home or Path(os.environ.get("AGY_HOME") or (Path.home() / ".gemini/antigravity-cli"))
    return (
        (base / "conversations" / f"{sid}.db").is_file()
        or (base / "presence" / f"{sid}.lock").exists()
        or (base / "brain" / sid).is_dir()
    )


def _model_embeds_effort(model: str | None) -> bool:
    m = (model or "").strip().lower()
    if not m:
        return False
    return m.endswith(_MODEL_EFFORT_SUFFIXES) or m in _FIXED_EFFORT_MODELS or m.startswith("gemini-pro-orchestrator-")


def _extract_model_from_args(args: Sequence[str]) -> str | None:
    selected: str | None = None
    idx = 0
    while idx < len(args):
        arg = str(args[idx])
        if arg == "--":
            break
        if arg == "--model" and idx + 1 < len(args):
            selected = str(args[idx + 1]).strip()
            idx += 2
            continue
        if arg.startswith("--model="):
            selected = arg[len("--model=") :].strip()
        idx += 1
    return selected


def build_agy_resume_args(
    base_args: Sequence[str],
    session_id: str | None,
    *,
    agy_home: Path | None = None,
) -> list[str]:
    """Strip stale resume flags from base_args and append --resume <id> if valid and present."""
    cleaned: list[str] = []
    args = list(base_args)
    resuming = is_valid_agy_session_id(session_id) and agy_conversation_exists(str(session_id), agy_home=agy_home)
    strip_redundant_effort = _model_embeds_effort(_extract_model_from_args(args))
    idx = 0
    while idx < len(args):
        arg = str(args[idx])
        if arg == "--":
            cleaned.extend(str(item) for item in args[idx:])
            break
        if arg in _STRIP_BOOL_FLAGS or any(arg.startswith(f"{flag}=") for flag in _STRIP_BOOL_FLAGS):
            idx += 1
            continue
        if arg in _STRIP_PROMPT_VALUE_FLAGS:
            idx += 2 if idx + 1 < len(args) else 1
            continue
        if any(arg.startswith(f"{flag}=") for flag in _STRIP_PROMPT_VALUE_FLAGS):
            idx += 1
            continue
        if arg in _STRIP_VALUE_FLAGS:
            idx += 2 if idx + 1 < len(args) and not str(args[idx + 1]).startswith("-") else 1
            continue
        if any(arg.startswith(f"{flag}=") for flag in _STRIP_VALUE_FLAGS):
            idx += 1
            continue
        if resuming and arg == "--agent":
            idx += 2 if idx + 1 < len(args) and not str(args[idx + 1]).startswith("-") else 1
            continue
        if resuming and arg.startswith("--agent="):
            idx += 1
            continue
        if strip_redundant_effort and arg == "--effort":
            idx += 2 if idx + 1 < len(args) and not str(args[idx + 1]).startswith("-") else 1
            continue
        if strip_redundant_effort and arg.startswith("--effort="):
            idx += 1
            continue
        cleaned.append(arg)
        idx += 1

    if resuming:
        cleaned.extend(["--resume", str(session_id).strip()])
    return cleaned
