#!/usr/bin/env python3
"""OSC 7577 Program Resume Protocol emitter for Antigravity CLI (agy)."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Mapping, Sequence

_AGY_BIN_NAMES = frozenset({"agy", "antigravity"})
_NON_INTERACTIVE_SUBCOMMANDS = frozenset(
    {
        "conversations",
        "acp",
        "mcp",
        "plugin",
        "plugins",
        "models",
        "usage",
        "update",
        "install",
        "help",
        "changelog",
        "agent",
        "agents",
        "agentview",
        "login",
        "logout",
        "server",
        "remote-control",
        "mic-serve",
    }
)
_NON_INTERACTIVE_FLAGS = frozenset(
    {"-p", "--print", "--prompt", "-h", "--help", "-v", "--version", "--hub", "--hub-port"}
)
_NON_INTERACTIVE_PREFIXES = ("--prompt=", "--print=", "-p=", "--hub=", "--hub-port=")
_PRESERVE_VALUE_FLAGS = frozenset(
    {
        "--model",
        "--effort",
        "--mode",
        "--settings",
        "--add-dir",
        "--agent",
        "--project",
        "--log-file",
        "--input-format",
        "--output-format",
        "--json-schema",
        "--print-timeout",
        "--remote-control-name",
    }
)
_PRESERVE_BOOL_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--no-server",
        "--remote-agent",
        "--remote-control",
        "--sandbox",
    }
)
_STRIP_BOOL_FLAGS = frozenset({"-c", "--continue", "--new-project", "--server", "--hub"})
_STRIP_VALUE_FLAGS = frozenset({"-r", "--resume", "--conversation", "--hub-port"})
_STRIP_PROMPT_VALUE_FLAGS = frozenset({"-i", "--prompt-interactive"})
_SESSION_FLAGS = ("--resume", "-r", "--conversation")
_MODEL_EFFORT_SUFFIXES = ("-none", "-low", "-medium", "-high", "-xhigh", "-max")
_FIXED_EFFORT_MODELS = frozenset({"gemini-pro-orchestrator", "gemini-pro-orchestrator-neon"})
_PRESENCE_LOCK_RE = re.compile(r"/presence/([^/]+)\.lock$")
_CONV_DB_RE = re.compile(r"/conversations/([^/]+)\.db$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")
_REEMIT_INTERVAL_S = 30.0


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mac_hex(body: str, token: str) -> str:
    """MAC framing: sha256(f'{body}:{token}') to stay protocol-compatible with

    factory/lib/osc7577.py and herdr-core. NOTE: this is secret-suffix SHA-256,
    not a true HMAC; switching to HMAC requires a coordinated herdr-core change.
    """
    return hashlib.sha256(f"{body}:{token}".encode("utf-8")).hexdigest()


def _secure_state_dir(path: Path) -> Path:
    """Create and validate an owner-only (0700), non-symlink state directory."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f"state directory {path} must be owner-owned and not a symlink")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError(f"state directory {path} must have mode 0700")
    return path


def _is_valid_pty_path(path: str) -> bool:
    if not path or path in {"/dev/ptmx", "/dev/tty"}:
        return False
    return path.startswith("/dev/pts/") or path.startswith("/dev/tty")


def is_valid_agy_session_id(value: Any) -> bool:
    """Return True if value is a safe, well-formed agy conversation ID."""
    return isinstance(value, str) and bool(_SESSION_ID_RE.match(value.strip()))


_is_valid_session_id = is_valid_agy_session_id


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
    mac = _mac_hex(body, token)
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
    mac = _mac_hex(body, token)
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def extract_session_id_from_cmdline(cmdline: Sequence[str]) -> str | None:
    """Extract a conversation/session ID from an agy argv list."""
    args = list(cmdline[1:]) if len(cmdline) > 1 else []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        for flag in _SESSION_FLAGS:
            if arg == flag and idx + 1 < len(args):
                candidate = args[idx + 1].strip()
                if _is_valid_session_id(candidate):
                    return candidate
                idx += 1
                break
            prefix = f"{flag}="
            if arg.startswith(prefix):
                candidate = arg[len(prefix) :].strip()
                if _is_valid_session_id(candidate):
                    return candidate
                break
        idx += 1
    return None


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


def _filter_agy_resume_args(
    args: Sequence[str],
    *,
    resuming: bool,
    reject_non_interactive_subcommands: bool = False,
) -> list[str] | None:
    strip_redundant_effort = _model_embeds_effort(_extract_model_from_args(args))
    filtered: list[str] = []
    idx = 0
    saw_positional = False
    while idx < len(args):
        arg = str(args[idx])
        if arg == "--":
            filtered.extend(str(item) for item in args[idx:])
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
        if reject_non_interactive_subcommands and arg in _PRESERVE_VALUE_FLAGS:
            filtered.append(arg)
            if idx + 1 < len(args):
                filtered.append(str(args[idx + 1]))
                idx += 2
            else:
                idx += 1
            continue
        if reject_non_interactive_subcommands and not saw_positional and not arg.startswith("-"):
            saw_positional = True
            if arg in _NON_INTERACTIVE_SUBCOMMANDS:
                return None
        filtered.append(arg)
        idx += 1
    return filtered


def sanitize_agy_resume_argv(cmdline: Sequence[str], session_id: str | None) -> list[str]:
    """Return a clean interactive agy resume argv list, or [] for non-interactive invocations."""
    if not cmdline:
        return []
    exe = str(cmdline[0]).strip()
    if not exe:
        return []
    base = os.path.basename(exe)
    if base in _AGY_BIN_NAMES:
        exe = base

    args = [str(item) for item in cmdline[1:]]
    for arg in args:
        if arg == "--":
            break
        if arg in _NON_INTERACTIVE_FLAGS or arg.startswith(_NON_INTERACTIVE_PREFIXES):
            return []

    resuming = is_valid_agy_session_id(session_id)
    filtered = _filter_agy_resume_args(
        args,
        resuming=resuming,
        reject_non_interactive_subcommands=True,
    )
    if filtered is None:
        return []

    result = [exe, *filtered]
    if resuming:
        result.extend(["--resume", str(session_id).strip()])
    return result


def build_agy_resume_args(
    base_args: Sequence[str],
    session_id: str | None,
    *,
    agy_home: Path | None = None,
) -> list[str]:
    """Strip stale resume flags from base_args and append --resume <id> if valid and present."""
    args = [str(item) for item in base_args]
    resuming = is_valid_agy_session_id(session_id) and agy_conversation_exists(str(session_id), agy_home=agy_home)
    cleaned = _filter_agy_resume_args(args, resuming=resuming)
    assert cleaned is not None
    if resuming:
        cleaned.extend(["--resume", str(session_id).strip()])
    return cleaned


def _read_proc_cmdline(pid_dir: Path) -> list[str]:
    try:
        raw = (pid_dir / "cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [part for part in raw.decode("utf-8", errors="replace").split("\x00") if part]


def _read_proc_ppid(pid_dir: Path) -> int | None:
    try:
        stat_text = (pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = stat_text.rfind(")")
    if rparen == -1:
        return None
    fields = stat_text[rparen + 1 :].split()
    if len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _is_agy_proc(pid_dir: Path) -> bool:
    cmdline = _read_proc_cmdline(pid_dir)
    if cmdline:
        exe_name = Path(cmdline[0]).name
        if exe_name in _AGY_BIN_NAMES:
            return True
    try:
        comm = (pid_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    return comm in _AGY_BIN_NAMES


def find_ancestor_agy_pid(start_pid: int | None = None, *, proc_root: Path = Path("/proc")) -> int | None:
    """Walk /proc/<pid>/stat up to locate the nearest ancestor agy process."""
    pid = os.getppid() if start_pid is None else int(start_pid)
    seen: set[int] = set()
    for _ in range(32):
        if pid <= 1 or pid in seen:
            return None
        seen.add(pid)
        pid_dir = proc_root / str(pid)
        if not pid_dir.is_dir():
            return None
        if _is_agy_proc(pid_dir):
            return pid
        ppid = _read_proc_ppid(pid_dir)
        if ppid is None:
            return None
        pid = ppid
    return None


def discover_agy_process_info(agy_pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, Any] | None:
    """Read cmdline, cwd, OSC7577_TOKEN, PTY path, and active session ID for an agy PID."""
    pid_dir = proc_root / str(int(agy_pid))
    if not pid_dir.is_dir():
        return None

    cmdline = _read_proc_cmdline(pid_dir)

    cwd: str | None = None
    try:
        cwd = os.readlink(pid_dir / "cwd")
    except OSError:
        cwd = None

    token: str | None = None
    try:
        raw_env = (pid_dir / "environ").read_bytes()
        for entry in raw_env.split(b"\x00"):
            if entry.startswith(b"OSC7577_TOKEN="):
                token = entry.split(b"=", 1)[1].decode("utf-8", errors="replace") or None
                break
    except OSError:
        token = None

    pty_path: str | None = None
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
            if pty_path is None and _is_valid_pty_path(target):
                pty_path = target
            lock_match = _PRESENCE_LOCK_RE.search(target)
            if lock_match and _is_valid_session_id(lock_match.group(1)):
                presence_sessions.append(lock_match.group(1))
            db_match = _CONV_DB_RE.search(target)
            if db_match and _is_valid_session_id(db_match.group(1)):
                conv_sessions.append(db_match.group(1))

    session_id: str | None = None
    if presence_sessions:
        session_id = presence_sessions[0]
    elif conv_sessions:
        session_id = conv_sessions[0]
    else:
        session_id = extract_session_id_from_cmdline(cmdline)

    return {
        "pid": int(agy_pid),
        "cmdline": cmdline,
        "cwd": cwd,
        "token": token,
        "pty_path": pty_path,
        "session_id": session_id,
    }


def _extract_payload_cwd(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    workspace = payload.get("workspace")
    if isinstance(workspace, Mapping):
        ws_dir = workspace.get("current_dir")
        if isinstance(ws_dir, str) and ws_dir:
            return ws_dir
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def _extract_payload_session_id(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("conversationId", "conversation_id", "session_id"):
        val = payload.get(key)
        if _is_valid_session_id(val):
            return str(val).strip()
    return None


def _check_dedup(
    state_dir: Path,
    agy_pid: int,
    token: str,
    resume_argv: Sequence[str],
    cwd: str | None,
    now_ts: float,
) -> tuple[bool, str, str]:
    state_file = state_dir / f"{agy_pid}.json"
    token_digest = _sha256_hex(token)[:16]
    report_digest = _sha256_hex(json.dumps({"argv": list(resume_argv), "cwd": cwd or ""}, sort_keys=True))[:16]
    try:
        if state_file.is_file():
            prev = json.loads(state_file.read_text(encoding="utf-8"))
            if (
                prev.get("token_digest") == token_digest
                and prev.get("report_digest") == report_digest
                and (now_ts - float(prev.get("ts", 0.0))) < _REEMIT_INTERVAL_S
            ):
                return True, token_digest, report_digest
    except (OSError, ValueError, TypeError):
        pass
    return False, token_digest, report_digest


def _write_dedup_state(
    state_dir: Path,
    agy_pid: int,
    token_digest: str,
    report_digest: str,
    now_ts: float,
) -> None:
    state_file = state_dir / f"{agy_pid}.json"
    try:
        _secure_state_dir(state_dir)
        tmp_file = state_dir / f"{agy_pid}.json.tmp.{os.getpid()}"
        tmp_file.write_text(
            json.dumps(
                {
                    "token_digest": token_digest,
                    "report_digest": report_digest,
                    "ts": now_ts,
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp_file, state_file)
    except OSError:
        pass


def _write_pty(pty_path: str, data: str) -> bool:
    if not _is_valid_pty_path(pty_path):
        return False
    fd: int | None = None
    try:
        fd = os.open(pty_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        os.write(fd, data.encode("utf-8"))
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def emit_for_agy(
    payload: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    proc_root: Path = Path("/proc"),
    state_dir: Path | None = None,
    now: float | None = None,
) -> bool:
    """Emit an OSC 7577 resume report to the ancestor agy process's PTY."""
    try:
        env_map = os.environ if env is None else env
        if env_map.get("OSC7577_DISABLE") == "1":
            return False

        agy_pid = find_ancestor_agy_pid(proc_root=proc_root)
        if agy_pid is None:
            return False

        info = discover_agy_process_info(agy_pid, proc_root=proc_root)
        if not info:
            return False

        token = info.get("token") or env_map.get("OSC7577_TOKEN")
        pty_path = info.get("pty_path")
        if not token or not pty_path or not _is_valid_pty_path(pty_path):
            return False

        session_id = _extract_payload_session_id(payload) or info.get("session_id")
        resume_argv = sanitize_agy_resume_argv(info.get("cmdline") or [], session_id)
        if not resume_argv:
            return False

        cwd = _extract_payload_cwd(payload) or info.get("cwd")
        now_ts = time.time() if now is None else float(now)
        runtime_dir = env_map.get("XDG_RUNTIME_DIR")
        if state_dir is not None:
            dedup_dir = Path(state_dir)
        elif runtime_dir:
            dedup_dir = Path(runtime_dir) / "agy-osc7577"
        else:
            dedup_dir = Path("/tmp") / f"agy-osc7577-{os.getuid()}"
        if state_dir is None:
            _secure_state_dir(dedup_dir)
        skip, token_digest, report_digest = _check_dedup(
            dedup_dir, agy_pid, token, resume_argv, cwd, now_ts
        )
        if skip:
            return False

        seq = build_osc7577_report(agy_pid, resume_argv, token, cwd=cwd, timestamp=int(now_ts))
        if not _write_pty(pty_path, seq):
            return False
        _write_dedup_state(dedup_dir, agy_pid, token_digest, report_digest, now_ts)
        return True
    except Exception:
        return False


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint supporting direct invocation and --hook mode."""
    parser = argparse.ArgumentParser(description="Emit OSC 7577 resume state for agy.")
    parser.add_argument("--hook", action="store_true", help="Run as an agy hook reading JSON stdin.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    payload: Mapping[str, Any] | None = None
    if args.hook:
        try:
            raw = sys.stdin.read()
            if raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, Mapping):
                    payload = parsed
        except Exception:
            payload = None
        emit_for_agy(payload)
        sys.stdout.write("{}")
        return 0

    emit_for_agy(None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
