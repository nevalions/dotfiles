"""Dual-backend Herdr adapters supporting both `herdr` (TUI) and `herdr-app` + `hc`."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TypeVar

try:
    from .dashboard import summarize_blocked_pane_output
except ImportError:
    from dashboard import summarize_blocked_pane_output

try:
    from .osc7577 import discover_agy_session_for_pid
except ImportError:
    from osc7577 import discover_agy_session_for_pid

T = TypeVar("T")

USER_LOCAL_PATH_EXPORT = 'export PATH="$HOME/.local/bin:$HOME/.gemini/antigravity-cli/bin:$PATH"'

SUBSCRIBE_TARGET_REFRESH_S = 5.0


AGY_EXPERIMENTS_REFRESHED_MARKER = "Experiments refreshed after login"
AGY_MODEL_PROPAGATED_MARKER = "Propagating selected model override to backend:"
AGY_MODEL_PROPAGATED_LABEL_RE = re.compile(
    r'Propagating selected model override to backend:\s*label="([^"]+)"'
)
AGY_SERVER_PID_RE = re.compile(r"Starting language server process with pid (\d+)\b")
AGY_AUTO_MODE_OVERRIDE_MARKER = "--mode: overriding agent mode to auto"
AGY_AUTO_MODE_ACTIVE_MARKER = "SetCycleMode called: auto"
AGY_CCPA_FALLBACK_MARKER = "falling back to CCPA"
AGY_MODEL_ERROR_RE = re.compile(
    r"(?:failed to apply model override|Failed to resolve model flag)",
    re.IGNORECASE,
)
AGY_MODEL_FLAG_FAILED_RE = re.compile(
    r"Failed to resolve model flag\b",
    re.IGNORECASE,
)
AGY_EXPERIMENTS_FAILED_RE = re.compile(
    r"Failed to refresh experiments:",
    re.IGNORECASE,
)
AGY_NETWORK_TIMEOUT_RE = re.compile(
    r"(?:TLS handshake timeout|FetchAvailableModels failed|Failed to poll FetchAvailableModels|Failed to refresh experiments|Eligibility check failed[^\n]*(?:\bEOF\b|unexpected EOF|context deadline exceeded|TLS handshake timeout|connection reset|i/o timeout|broken pipe)|loadCodeAssist[^\n]*(?:context deadline exceeded|\bEOF\b|unexpected EOF|connection reset|i/o timeout|broken pipe|TLS handshake timeout))",
    re.IGNORECASE,
)
AGY_ELIGIBILITY_ERROR_RE = re.compile(
    r"(?:"
    r"Eligibility\s+check\s+failed(?:[^\n]*(?:\n[ \t]+[^\n○▸●>❯›─━═⚠][^\n]*){0,4})?"
    r"|Post\s+[\"']?https?://[^\s\"']*loadCodeAssist[\"']?:[^\n]*(?:\bEOF\b|unexpected\s+EOF|context\s+deadline\s+exceeded|TLS\s+handshake\s+timeout|connection\s+reset|i/o\s+timeout|broken\s+pipe)"
    r")",
    re.IGNORECASE,
)
AGY_PERMANENT_ELIGIBILITY_RE = re.compile(
    r"(?:FAILED_PRECONDITION|PERMISSION_DENIED|UNAUTHENTICATED|unsupported\s+(?:region|location|country)|not\s+eligible|invalid_grant|\bstatus\s*40[13]\b|\b40[13]\s+(?:Unauthorized|Forbidden)\b)",
    re.IGNORECASE,
)


def classify_agy_eligibility_error(text: str | None) -> str | None:
    """Classify an AGY Eligibility Check / loadCodeAssist error snippet, or return None."""
    if not text:
        return None
    matches = list(AGY_ELIGIBILITY_ERROR_RE.finditer(text))
    if not matches:
        return None
    latest = matches[-1].group(0)
    if AGY_PERMANENT_ELIGIBILITY_RE.search(latest):
        return "eligibility_permanent"
    return "eligibility_network_error"

_MODEL_MATCH_IGNORE_TOKENS = frozenset({"gemini", "pro"})


def _extract_model_from_agy_args(args: Sequence[str] | None) -> str | None:
    if not args:
        return None
    items = [str(a) for a in args]
    for i, tok in enumerate(items):
        if tok == "--model" and i + 1 < len(items):
            val = items[i + 1].strip()
            return val or None
        if tok.startswith("--model="):
            val = tok.split("=", 1)[1].strip()
            return val or None
    return None


def agy_model_matches_label(expected_model: str | None, propagated_label: str | None) -> bool:
    """Return True when AGY's propagated display label matches the requested CLI --model ID."""
    exp = str(expected_model or "").strip().lower()
    lbl = str(propagated_label or "").strip().lower()
    if not exp or not lbl:
        return True
    exp_tokens = [t for t in re.findall(r"[a-z0-9]+", exp) if t]
    lbl_tokens = [t for t in re.findall(r"[a-z0-9]+", lbl) if t]
    if not exp_tokens or not lbl_tokens:
        return True
    lbl_set = set(lbl_tokens)
    if exp == "gemini-pro-orchestrator":
        return "orchestrator" in lbl_set and "neon" not in lbl_set
    if exp == "gemini-pro-orchestrator-neon":
        return "orchestrator" in lbl_set and "neon" in lbl_set
    sig_tokens: list[str] = []
    for idx, tok in enumerate(exp_tokens):
        if tok == "gemini":
            continue
        if idx == 1 and exp_tokens[0] == "gemini" and tok.isdigit():
            continue
        sig_tokens.append(tok)
    if len(sig_tokens) > 1 and "pro" in sig_tokens:
        sig_tokens = [tok for tok in sig_tokens if tok != "pro"]
    if not sig_tokens:
        return True
    return all(tok in lbl_set for tok in sig_tokens)


def _extract_agy_pid_from_hc_raw(raw: Mapping[str, Any] | None) -> int | None:
    if not isinstance(raw, Mapping):
        return None
    fg = raw.get("foreground")
    if isinstance(fg, Mapping):
        fg_pid = fg.get("pid")
        if isinstance(fg_pid, int) and not isinstance(fg_pid, bool) and fg_pid > 0:
            fg_name = Path(str(fg.get("name") or "").strip()).name.lower()
            if fg_name in ("agy", "antigravity"):
                return fg_pid
            fg_argv = fg.get("argv")
            if (
                isinstance(fg_argv, list)
                and fg_argv
                and isinstance(fg_argv[0], str)
                and Path(fg_argv[0]).name.lower() in ("agy", "antigravity")
            ):
                return fg_pid
    return None


def _extract_agy_argv_from_hc_raw(raw: Mapping[str, Any] | None) -> list[str] | None:
    if not isinstance(raw, Mapping):
        return None
    fg = raw.get("foreground")
    if isinstance(fg, Mapping):
        fg_argv = fg.get("argv")
        if isinstance(fg_argv, list):
            return [item for item in fg_argv if isinstance(item, str)]
    return None


def _extract_log_file_from_agy_args(args: Sequence[str] | None) -> Path | None:
    if not args:
        return None
    last_val: str | None = None
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if tok == "--log-file":
            if i + 1 < n:
                cand = str(args[i + 1]).strip()
                if cand:
                    last_val = cand
                i += 2
                continue
            break
        if tok.startswith("--log-file="):
            cand = tok.split("=", 1)[1].strip()
            if cand:
                last_val = cand
        i += 1
    return Path(last_val) if last_val else None


def _normalize_proc_path(path: Path | str) -> str:
    raw = str(path)
    try:
        return os.path.realpath(raw)
    except OSError:
        return os.path.abspath(raw)


def _read_proc_ppid(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    try:
        stat_text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    fields = stat_text[rparen + 1 :].split()
    if len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _is_agy_log_shared_in_proc(
    log_path: Path,
    own_pid: int,
    *,
    proc_root: Path = Path("/proc"),
) -> bool:
    if own_pid <= 0:
        return False
    target_norm = _normalize_proc_path(log_path)
    own_ppid = _read_proc_ppid(own_pid, proc_root=proc_root)
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        other_pid = int(entry.name)
        if other_pid == own_pid or other_pid == own_ppid:
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            continue
        if comm not in _AGY_PROCESS_NAMES:
            continue
        other_ppid = _read_proc_ppid(other_pid, proc_root=proc_root)
        if other_ppid == own_pid:
            continue
        for fd in ("1", "2"):
            try:
                link_target = os.readlink(str(entry / "fd" / fd))
            except OSError:
                continue
            if _normalize_proc_path(link_target) == target_norm:
                return True
    return False


def _resolve_agy_cli_log_path(
    pid: int,
    *,
    argv: Sequence[str] | None = None,
    proc_root: Path = Path("/proc"),
) -> Path | None:
    if pid <= 0:
        return None
    if argv is not None:
        cand = _extract_log_file_from_agy_args(argv)
        if cand is not None and cand.is_file():
            return cand
    for fd in ("1", "2"):
        try:
            target = os.readlink(str(proc_root / str(pid) / "fd" / fd))
        except OSError:
            continue
        p = Path(target)
        if p.name.startswith("cli-") and p.name.endswith(".log") and p.is_file():
            return p
    if argv is None:
        try:
            raw_cmdline = (proc_root / str(pid) / "cmdline").read_bytes()
        except OSError:
            return None
        cmdline = [part.decode("utf-8", errors="ignore") for part in raw_cmdline.split(b"\x00") if part]
        cand = _extract_log_file_from_agy_args(cmdline)
        if cand is not None and cand.is_file():
            return cand
    return None


def _agy_log_bootstrap_status(
    log_path: Path,
    *,
    require_model: bool = False,
    require_auto_mode: bool | None = None,
    expected_model: str | None = None,
    expected_pid: int | None = None,
    shared_log_hint: bool = False,
) -> dict[str, Any]:
    try:
        text = log_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {
            "ready": False,
            "experiments_refreshed": False,
            "model_propagated": False,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "unknown",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "model_flag_network_induced": False,
            "network_timeouts": 0,
            "eligibility_errors": 0,
            "log_readable": False,
            "shared_log": False,
            "log_path": str(log_path),
            "excerpt": "",
        }
    server_pids = {int(m.group(1)) for m in AGY_SERVER_PID_RE.finditer(text)}
    shared_log = (
        bool(shared_log_hint)
        or len(server_pids) > 1
        or (expected_pid is not None and bool(server_pids) and int(expected_pid) not in server_pids)
    )
    if shared_log:
        return {
            "ready": True,
            "experiments_refreshed": True,
            "model_propagated": True,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "not_requested",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "model_flag_network_induced": False,
            "network_timeouts": 0,
            "eligibility_errors": 0,
            "log_readable": False,
            "shared_log": True,
            "log_path": str(log_path),
            "excerpt": "",
        }
    lines = text.splitlines()
    exp_ok = AGY_EXPERIMENTS_REFRESHED_MARKER in text
    model_ok = AGY_MODEL_PROPAGATED_MARKER in text
    propagated_labels = AGY_MODEL_PROPAGATED_LABEL_RE.findall(text)
    propagated_model_label = propagated_labels[-1].strip() if propagated_labels else None
    model_mismatch = bool(
        expected_model
        and propagated_model_label
        and not agy_model_matches_label(expected_model, propagated_model_label)
    )
    model_resolution_errors = sum(1 for line in lines if AGY_MODEL_ERROR_RE.search(line))
    model_flag_failed = sum(1 for line in lines if AGY_MODEL_FLAG_FAILED_RE.search(line))
    experiments_failed = bool(AGY_EXPERIMENTS_FAILED_RE.search(text))
    model_permanently_failed = (not model_ok) and (model_flag_failed >= 2)
    network_timeouts = sum(1 for line in lines if AGY_NETWORK_TIMEOUT_RE.search(line))
    eligibility_errors = sum(1 for line in lines if AGY_ELIGIBILITY_ERROR_RE.search(line))
    model_flag_network_induced = bool(
        model_permanently_failed and (network_timeouts > 0 or eligibility_errors > 0)
    )
    if AGY_AUTO_MODE_ACTIVE_MARKER in text:
        auto_mode = "active"
    elif AGY_AUTO_MODE_OVERRIDE_MARKER in text:
        auto_mode = "missing"
    else:
        auto_mode = "not_requested"
    if require_auto_mode is True:
        auto_ok = auto_mode == "active"
    elif require_auto_mode is False:
        auto_ok = True
    else:
        auto_ok = auto_mode != "missing"
    diag_lines: list[str] = []
    elig_lines: list[str] = []
    other_network_lines: list[str] = []
    play_log_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        is_diag = bool(
            AGY_MODEL_FLAG_FAILED_RE.search(stripped)
            or AGY_MODEL_ERROR_RE.search(stripped)
            or AGY_EXPERIMENTS_FAILED_RE.search(stripped)
            or AGY_CCPA_FALLBACK_MARKER in stripped
            or (model_mismatch and AGY_MODEL_PROPAGATED_MARKER in stripped)
        )
        if is_diag:
            diag_lines.append(stripped)
        elif AGY_ELIGIBILITY_ERROR_RE.search(stripped):
            elig_lines.append(stripped)
        elif AGY_NETWORK_TIMEOUT_RE.search(stripped):
            if "play.googleapis.com/log" in stripped.lower():
                play_log_lines.append(stripped)
            else:
                other_network_lines.append(stripped)
    net_lines = other_network_lines if (other_network_lines or elig_lines) else play_log_lines
    selected: list[str] = []
    if diag_lines:
        selected.extend(diag_lines[-2:])
    if elig_lines:
        selected.extend(elig_lines[-2:])
    remaining_slots = max(0, 6 - len(selected))
    if remaining_slots and net_lines:
        selected.extend(net_lines[-remaining_slots:])
    excerpt = "\n".join(selected)
    if len(excerpt) > 500:
        if diag_lines and (elig_lines or net_lines):
            d_part = "\n".join(diag_lines[-2:])
            if len(d_part) > 249:
                d_part = diag_lines[-1][:249]
            tail_pool = (
                (elig_lines[-2:] + net_lines[-2:])
                if (elig_lines and net_lines)
                else (elig_lines[-3:] or net_lines[-3:])
            )
            t_part = "\n".join(tail_pool)
            rem = 500 - len(d_part) - 1
            excerpt = f"{d_part}\n{t_part[-rem:]}" if rem > 0 else d_part[:500]
        else:
            excerpt = excerpt[-500:]
    return {
        "ready": exp_ok and (not require_model or (model_ok and not model_mismatch)) and auto_ok,
        "experiments_refreshed": exp_ok,
        "model_propagated": model_ok,
        "propagated_model_label": propagated_model_label,
        "model_mismatch": model_mismatch,
        "auto_mode": auto_mode,
        "ccpa_fallback": AGY_CCPA_FALLBACK_MARKER in text,
        "model_resolution_errors": model_resolution_errors,
        "model_flag_failed": model_flag_failed,
        "experiments_failed": experiments_failed,
        "model_permanently_failed": model_permanently_failed,
        "model_flag_network_induced": model_flag_network_induced,
        "network_timeouts": network_timeouts,
        "eligibility_errors": eligibility_errors,
        "log_readable": True,
        "shared_log": False,
        "log_path": str(log_path),
        "excerpt": excerpt,
    }


def _agy_log_is_bootstrap_ready(
    log_path: Path,
    *,
    require_model: bool = False,
    require_auto_mode: bool | None = None,
    expected_model: str | None = None,
) -> bool:
    return bool(
        _agy_log_bootstrap_status(
            log_path,
            require_model=require_model,
            require_auto_mode=require_auto_mode,
            expected_model=expected_model,
        )["ready"]
    )


def _agy_log_has_experiments_refreshed(log_path: Path) -> bool:
    return _agy_log_is_bootstrap_ready(log_path, require_model=False)


def with_user_local_path(command: str) -> str:
    """Prepend an exported user-local PATH prefix if not already present."""
    if command.lstrip().startswith(USER_LOCAL_PATH_EXPORT):
        return command
    return f"{USER_LOCAL_PATH_EXPORT}; {command}"


_SHELL_PROCESS_NAMES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "fish",
        "nu",
        "dash",
        "ksh",
        "csh",
        "tcsh",
        "pwsh",
        "powershell",
        "cmd",
    }
)
_AGY_PROCESS_NAMES = frozenset({"agy", "antigravity"})


class HerdrError(RuntimeError):
    """Raised when a Herdr CLI invocation fails or cannot be executed."""

    def __init__(self, message: str, returncode: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def run_cli(
    argv: list[str],
    *,
    timeout: float | None = 30.0,
    parse_json: bool = True,
) -> Any:
    """Execute a CLI command and optionally parse JSON stdout."""
    binary = argv[0] if argv else ""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HerdrError(
            f"{binary} binary not found: {binary}",
            returncode=127,
            stderr=str(exc),
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raw_stderr = exc.stderr
        if isinstance(raw_stderr, bytes):
            stderr_text = raw_stderr.decode("utf-8", errors="replace")
        else:
            stderr_text = raw_stderr or ""
        raise HerdrError(
            f"{' '.join(argv)} timed out after {timeout}s",
            returncode=124,
            stderr=stderr_text,
        ) from exc

    if proc.returncode != 0:
        stderr = proc.stderr or ""
        detail = stderr.strip() or (proc.stdout or "").strip() or f"exit status {proc.returncode}"
        raise HerdrError(
            f"{' '.join(argv)} failed ({proc.returncode}): {detail}",
            returncode=proc.returncode,
            stderr=stderr,
        )

    stdout = proc.stdout or ""
    if not parse_json:
        return stdout

    stripped = stdout.strip()
    if not stripped:
        return {"raw": stdout}
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return {"raw": stdout}
    if isinstance(parsed, (dict, list)):
        return parsed
    return {"raw": stdout}


def retry_on_transient(
    fn: Callable[[], T],
    *,
    retries: int,
    delay_s: float,
    is_transient: Callable[[HerdrError], bool],
    exhaustion_msg: str,
) -> T:
    """Retry `fn` on transient `HerdrError` failures."""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            return fn()
        except HerdrError as exc:
            if is_transient(exc) and attempt + 1 < attempts:
                if delay_s > 0:
                    time.sleep(delay_s)
                continue
            raise
    raise HerdrError(exhaustion_msg)


def unwrap_result(payload: Any) -> dict[str, Any]:
    """Return `payload['result']` when present and a dict, else `payload` if dict, else `{}`."""
    if isinstance(payload, dict):
        result = payload.get("result")
        if isinstance(result, dict):
            return result
        return payload
    return {}


def find_tui_socket(
    *,
    socket_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate an active Herdr TUI Unix domain socket if present."""
    active_env = os.environ if env is None else env
    if socket_path is not None:
        candidate = Path(socket_path).expanduser()
        return candidate if candidate.exists() else None

    env_socket = active_env.get("HERDR_SOCKET", "").strip()
    if env_socket:
        candidate = Path(env_socket).expanduser()
        return candidate if candidate.exists() else None

    config_dirs: list[Path] = [Path.home() / ".config" / "herdr"]
    xdg_config = active_env.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        xdg_herdr = Path(xdg_config).expanduser() / "herdr"
        if xdg_herdr not in config_dirs:
            config_dirs.insert(0, xdg_herdr)

    for cfg_dir in config_dirs:
        if not cfg_dir.is_dir():
            continue
        default_sock = cfg_dir / "herdr.sock"
        if default_sock.exists():
            return default_sock
        matches = sorted(p for p in cfg_dir.glob("*.sock") if p.exists())
        if matches:
            return matches[0]
    return None


def _is_tui_pane_busy(exc: HerdrError) -> bool:
    err_text = f"{exc} {exc.stderr}".lower()
    return "agent_pane_busy" in err_text or "not an available shell" in err_text


_SHELL_APPS = frozenset(
    {"sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "ash", "nu", "nushell", "pwsh"}
)
_ACTIVE_AGENT_STATUSES = frozenset({"idle", "working", "blocked", "done"})


def _is_shell_app(app: Any) -> bool:
    if not isinstance(app, str) or not app.strip():
        return False
    return Path(app.strip()).name.lower() in _SHELL_APPS


def _extract_hc_status_details(raw_status: Any) -> tuple[str | None, str | None, str | None]:
    if isinstance(raw_status, dict):
        raw_state = raw_status.get("state")
        raw_kind = raw_status.get("kind")
        raw_msg = raw_status.get("msg")
        state = str(raw_state) if isinstance(raw_state, str) and raw_state else None
        kind = str(raw_kind) if isinstance(raw_kind, str) and raw_kind else None
        msg = str(raw_msg) if isinstance(raw_msg, str) and raw_msg else None
        return state, kind, msg
    if isinstance(raw_status, str) and raw_status:
        return raw_status, None, None
    return None, None, None


def _extract_hc_status(raw_status: Any) -> str | None:
    state, _, _ = _extract_hc_status_details(raw_status)
    return state


def _foreground_process_name(raw: Mapping[str, Any]) -> str | None:
    fg = raw.get("foreground")
    if isinstance(fg, Mapping):
        name = fg.get("name")
        if isinstance(name, str) and name.strip():
            return Path(name.strip()).name.lower()
        argv = fg.get("argv")
        if isinstance(argv, list) and argv and isinstance(argv[0], str) and argv[0].strip():
            return Path(argv[0].strip()).name.lower()
    elif isinstance(fg, str) and fg.strip():
        return Path(fg.strip()).name.lower()
    return None


def _is_shell_foreground(raw: Mapping[str, Any]) -> bool:
    fg_name = _foreground_process_name(raw)
    return fg_name in _SHELL_PROCESS_NAMES if fg_name else False


def _is_app_transient_error(exc: HerdrError) -> bool:
    err_text = f"{exc} {exc.stderr}".lower()
    return any(
        token in err_text
        for token in (
            "agent_pane_busy",
            "not an available shell",
            "not ready",
            "temporarily unavailable",
            "starting",
            "busy",
        )
    )


def _probe_herdr_app(app_binary: str) -> bool:
    if not shutil.which(app_binary):
        return False
    try:
        proc = subprocess.run(
            [app_binary, "status"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_hc(hc_binary: str) -> bool:
    if not shutil.which(hc_binary):
        return False
    try:
        proc = subprocess.run(
            [hc_binary, "server", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _is_app_window_unavailable(exc: HerdrError) -> bool:
    if exc.returncode == 127:
        return True
    err_text = f"{exc} {exc.stderr}".lower()
    return any(
        token in err_text
        for token in (
            "binary not found",
            "not running",
            "no window",
            "herdr-app.sock",
            "connection refused",
            "no such file",
            "could not connect",
            "cannot connect",
            "socket",
        )
    )


def _strip_machine_prefix(identifier: str, machine: str | None) -> str:
    if machine and identifier.startswith(f"{machine}/"):
        return identifier[len(machine) + 1 :]
    return identifier


def _qualify_machine_id(identifier: str, machine: str | None) -> str:
    if machine and identifier and not identifier.startswith(f"{machine}/"):
        return f"{machine}/{identifier}"
    return identifier


def _collect_doc_panes(node: Any) -> list[dict[str, Any]]:
    if not isinstance(node, dict):
        return []
    node_type = node.get("type")
    if node_type == "block":
        content = node.get("content")
        if isinstance(content, dict) and isinstance(content.get("terminal"), str):
            return [
                {
                    "pane": node.get("id"),
                    "terminal": content.get("terminal"),
                    "name": node.get("title"),
                }
            ]
        return []
    out: list[dict[str, Any]] = []
    for child in node.get("children") or []:
        out.extend(_collect_doc_panes(child))
    return out


def _split_doc_node(
    node: Any,
    target_pane_id: str,
    new_block: dict[str, Any],
    split_type: str,
) -> tuple[Any, bool]:
    if not isinstance(node, dict):
        return node, False
    if node.get("type") == "block":
        if node.get("id") == target_pane_id:
            wrapper: dict[str, Any] = {
                "type": split_type,
                "id": f"s{uuid.uuid4().hex}",
                "children": [node, new_block],
            }
            if "size" in node:
                wrapper["size"] = node.pop("size")
            return wrapper, True
        return node, False

    children = node.get("children")
    if not isinstance(children, list):
        return node, False

    if node.get("type") == split_type:
        for idx, child in enumerate(children):
            if isinstance(child, dict) and child.get("type") == "block" and child.get("id") == target_pane_id:
                children.insert(idx + 1, new_block)
                return node, True

    for idx, child in enumerate(children):
        updated, matched = _split_doc_node(child, target_pane_id, new_block, split_type)
        if matched:
            children[idx] = updated
            return node, True
    return node, False


def _remove_doc_node(node: Any, target_pane_id: str) -> tuple[Any | None, str | None, bool]:
    if not isinstance(node, dict):
        return node, None, False
    if node.get("type") == "block":
        if node.get("id") == target_pane_id:
            content = node.get("content")
            term_id = content.get("terminal") if isinstance(content, dict) else None
            return None, str(term_id) if isinstance(term_id, str) else None, True
        return node, None, False

    children = node.get("children")
    if not isinstance(children, list):
        return node, None, False

    new_children: list[Any] = []
    removed_term: str | None = None
    matched_any = False
    for child in children:
        updated, term_id, matched = _remove_doc_node(child, target_pane_id)
        if matched:
            matched_any = True
            if term_id:
                removed_term = term_id
        if updated is not None:
            new_children.append(updated)

    if not matched_any:
        return node, None, False
    if not new_children:
        return None, removed_term, True
    if len(new_children) == 1:
        sole = new_children[0]
        if isinstance(sole, dict) and "size" in node and "size" not in sole:
            sole["size"] = node["size"]
        return sole, removed_term, True
    node["children"] = new_children
    return node, removed_term, True


def _rename_doc_node(node: Any, target_pane_id: str, name: str) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("type") == "block":
        if node.get("id") == target_pane_id:
            node["title"] = name
            return True
        return False
    for child in node.get("children") or []:
        if _rename_doc_node(child, target_pane_id, name):
            return True
    return False


def detect_herdr_backend(
    *,
    backend: str | None = None,
    socket_path: str | None = None,
    app_binary: str = "herdr-app",
    hc_binary: str = "hc",
    env: Mapping[str, str] | None = None,
    app_probe: Callable[[str], bool] | None = None,
    hc_probe: Callable[[str], bool] | None = None,
) -> str:
    """Resolve which Herdr backend (`tui` or `app`) should be used."""
    if backend is not None:
        normalized = backend.strip().lower()
        if normalized in ("tui", "app"):
            return normalized
        if normalized not in ("", "auto"):
            raise ValueError(f"Unsupported herdr backend: {backend!r}")

    active_env = os.environ if env is None else env
    env_backend = active_env.get("FACTORY_HERDR_BACKEND", "").strip().lower()
    if env_backend in ("tui", "app"):
        return env_backend

    if active_env.get("HERDR_ENV") == "1":
        return "tui"

    if active_env.get("HC_TERMINAL_ID", "").strip():
        return "app"

    if find_tui_socket(socket_path=socket_path, env=active_env) is not None:
        return "tui"

    probe = app_probe if app_probe is not None else _probe_herdr_app
    if probe(app_binary):
        return "app"

    if hc_probe is not None:
        if hc_probe(hc_binary):
            return "app"
    elif app_probe is None and _probe_hc(hc_binary):
        return "app"

    return "tui"


class HerdrBackend(ABC):
    """Abstract contract implemented by Herdr TUI and Herdr App backends."""

    name: str

    @abstractmethod
    def is_inside_herdr(self) -> bool:
        ...

    def can_read_agents(self) -> bool:
        """Return True if this backend can reach a local Herdr server to list agents."""
        return self.is_inside_herdr()

    @abstractmethod
    def workspace_list(self) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    def workspace_create(
        self,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def workspace_focus(self, workspace_id: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        ...

    @abstractmethod
    def workspace_report_metadata(
        self,
        workspace_id: str,
        *,
        source: str = "factory-ctl",
        tokens: dict[str, str] | None = None,
        clear_tokens: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def worktree_create(
        self,
        cwd: str,
        branch: str,
        base: str | None = None,
        label: str | None = None,
        path: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def worktree_open(
        self,
        cwd: str,
        path: str | None = None,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    def pane_split(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def pane_close(self, pane_id: str) -> dict[str, Any]:
        ...

    def pane_is_shell(self, pane_id: str) -> bool:
        """Return True if the pane currently hosts an interactive shell rather than an agent."""
        return False

    def pane_set_label(self, pane_id: str, key: str, value: str) -> bool:
        """Set a metadata label on a pane's underlying terminal."""
        return False

    def stop_pane_agent(self, pane_id: str, timeout_s: float = 5.0) -> bool:
        """Stop an active foreground agent inside a pane without closing its shell."""
        return False

    def agy_bootstrap_status(
        self,
        target: str,
        *,
        require_model: bool = True,
        require_auto_mode: bool | None = None,
        expected_model: str | None = None,
    ) -> dict[str, Any]:
        """Return AGY cli-*.log bootstrap markers (defaults to ready when uninspectable)."""
        return {
            "ready": True,
            "experiments_refreshed": True,
            "model_propagated": True,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "not_requested",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "model_flag_network_induced": False,
            "network_timeouts": 0,
            "eligibility_errors": 0,
            "log_readable": False,
            "shared_log": False,
            "log_path": "",
            "excerpt": "",
        }

    def is_agy_bootstrap_ready(
        self,
        target: str,
        *,
        require_model: bool = True,
        expected_model: str | None = None,
    ) -> bool:
        """Return True if an AGY pane's startup model and experiment bootstrap is complete (or uninspectable)."""
        return True

    @abstractmethod
    def agent_list(self) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    def agent_get(self, target: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def agent_start(
        self,
        name: str,
        kind: str,
        pane_id: str,
        args: list[str] | None = None,
        timeout_ms: int = 30000,
        busy_retries: int = 10,
        busy_delay_s: float = 0.4,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def agent_prompt(
        self,
        target: str,
        text: str,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def agent_read(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> str:
        ...

    @abstractmethod
    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
        *,
        space_name: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def subscribe_events(
        self,
        pane_ids: list[str] | Callable[[], list[str]],
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> bool:
        ...


class HerdrTuiBackend(HerdrBackend):
    """Backend driving the classic `herdr` TUI CLI and Unix domain socket."""

    name = "tui"

    def __init__(
        self,
        binary: str = "herdr",
        socket_path: str | None = None,
        run_fn: Callable[[list[str], float | None], dict[str, Any]] | None = None,
    ) -> None:
        self.binary = binary
        self.socket_path = socket_path
        self._run_fn = run_fn

    def _run(self, args: list[str], timeout: float | None = 30.0) -> dict[str, Any]:
        if self._run_fn is not None:
            return self._run_fn(args, timeout)
        parsed = run_cli([self.binary, *args], timeout=timeout, parse_json=True)
        if isinstance(parsed, dict):
            return parsed
        return {"raw": json.dumps(parsed)}

    def is_inside_herdr(self) -> bool:
        return os.environ.get("HERDR_ENV") == "1"

    def can_read_agents(self) -> bool:
        return self.is_inside_herdr() or bool(find_tui_socket(socket_path=self.socket_path))

    def workspace_list(self) -> list[dict[str, Any]]:
        result = unwrap_result(self._run(["workspace", "list"]))
        workspaces = result.get("workspaces", [])
        return list(workspaces) if isinstance(workspaces, list) else []

    def workspace_create(
        self,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        args = ["workspace", "create", "--label", name]
        if cwd is not None:
            args.extend(["--cwd", cwd])
        args.append("--focus" if focus else "--no-focus")
        return unwrap_result(self._run(args))

    def workspace_focus(self, workspace_id: str) -> dict[str, Any]:
        return unwrap_result(self._run(["workspace", "focus", workspace_id]))

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        return unwrap_result(self._run(["workspace", "close", workspace_id]))

    def find_socket(self) -> Path | None:
        return find_tui_socket(socket_path=self.socket_path)

    def _socket_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        sock_path = self.find_socket()
        if sock_path is None:
            return None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
        except OSError:
            return None
        try:
            req = json.dumps({"id": f"factory:{method}", "method": method, "params": params}) + "\n"
            sock.sendall(req.encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not line:
                return None
            parsed = json.loads(line)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, ValueError):
            return None
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        resp = self._socket_request(
            "workspace.move",
            {"workspace_id": workspace_id, "insert_index": int(insert_index)},
        )
        return resp is not None and "error" not in resp

    def workspace_report_metadata(
        self,
        workspace_id: str,
        *,
        source: str = "factory-ctl",
        tokens: dict[str, str] | None = None,
        clear_tokens: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        args = ["workspace", "report-metadata", workspace_id, "--source", source]
        for key, value in (tokens or {}).items():
            args.extend(["--token", f"{key}={value}"])
        for key in clear_tokens or []:
            args.extend(["--clear-token", key])
        if ttl_ms is not None:
            args.extend(["--ttl-ms", str(int(ttl_ms))])
        return unwrap_result(self._run(args, timeout=5.0))

    def worktree_create(
        self,
        cwd: str,
        branch: str,
        base: str | None = None,
        label: str | None = None,
        path: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        args = ["worktree", "create", "--cwd", cwd, "--branch", branch]
        if base is not None:
            args.extend(["--base", base])
        if label is not None:
            args.extend(["--label", label])
        if path is not None:
            args.extend(["--path", path])
        args.append("--focus" if focus else "--no-focus")
        if trust_repository:
            args.append("--trust-repository")
        return unwrap_result(self._run(args))

    def worktree_open(
        self,
        cwd: str,
        path: str | None = None,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        args = ["worktree", "open", "--cwd", cwd]
        if path is not None:
            args.extend(["--path", path])
        elif branch is not None:
            args.extend(["--branch", branch])
        else:
            raise ValueError("worktree_open requires either path or branch")
        if label is not None:
            args.extend(["--label", label])
        args.append("--focus" if focus else "--no-focus")
        if trust_repository:
            args.append("--trust-repository")
        return unwrap_result(self._run(args))

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        args = ["pane", "list"]
        if workspace_id:
            args.extend(["--workspace", workspace_id])
        result = unwrap_result(self._run(args))
        panes = result.get("panes", [])
        return list(panes) if isinstance(panes, list) else []

    def pane_split(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        if direction not in ("right", "down"):
            raise ValueError(f"Unsupported split direction: {direction!r}")
        args = ["pane", "split", pane_id, "--direction", direction]
        if cwd is not None:
            args.extend(["--cwd", cwd])
        args.append("--focus" if focus else "--no-focus")
        return unwrap_result(self._run(args))

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        return unwrap_result(self._run(["pane", "run", pane_id, command]))

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        return unwrap_result(self._run(["pane", "close", pane_id]))

    def agent_list(self) -> list[dict[str, Any]]:
        result = unwrap_result(self._run(["agent", "list"]))
        agents = result.get("agents", [])
        return list(agents) if isinstance(agents, list) else []

    def agent_get(self, target: str) -> dict[str, Any]:
        result = unwrap_result(self._run(["agent", "get", target]))
        agent = result.get("agent")
        if isinstance(agent, dict):
            return agent
        return result

    def agent_start(
        self,
        name: str,
        kind: str,
        pane_id: str,
        args: list[str] | None = None,
        timeout_ms: int = 30000,
        busy_retries: int = 10,
        busy_delay_s: float = 0.4,
    ) -> dict[str, Any]:
        cmd = [
            "agent",
            "start",
            name,
            "--kind",
            kind,
            "--pane",
            pane_id,
            "--timeout",
            str(timeout_ms),
        ]
        if args:
            cmd.extend(["--", *args])
        subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0)
        return retry_on_transient(
            lambda: unwrap_result(self._run(cmd, timeout=subprocess_timeout)),
            retries=busy_retries,
            delay_s=busy_delay_s,
            is_transient=_is_tui_pane_busy,
            exhaustion_msg=f"herdr agent start {name} exhausted retries",
        )

    def agent_prompt(
        self,
        target: str,
        text: str,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        cmd = ["agent", "prompt", target, text]
        if wait:
            cmd.append("--wait")
        if timeout_ms is not None:
            cmd.extend(["--timeout", str(timeout_ms)])
        if wait:
            subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0) if timeout_ms is not None else None
        else:
            subprocess_timeout = 30.0
        return unwrap_result(self._run(cmd, timeout=subprocess_timeout))

    def agent_read(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> str:
        data = self._run(["agent", "read", target, "--source", source, "--lines", str(lines)])
        if "raw" in data and len(data) == 1:
            return str(data["raw"])
        result = unwrap_result(data)
        read_obj = result.get("read")
        if isinstance(read_obj, dict) and isinstance(read_obj.get("text"), str):
            return read_obj["text"]
        if isinstance(result.get("text"), str):
            return result["text"]
        return ""

    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
        *,
        space_name: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        cmd = ["notification", "show", title]
        if body is not None:
            cmd.extend(["--body", body])
        if sound is not None:
            norm_s = "request" if sound.strip().lower() == "permission" else sound
            cmd.extend(["--sound", norm_s])
        return unwrap_result(self._run(cmd))

    def subscribe_events(
        self,
        pane_ids: list[str] | Callable[[], list[str]],
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> bool:
        """Subscribe over the TUI socket; a callable pane_ids is resolved once per call (the caller reconnects frequently)."""
        if callable(pane_ids):
            pane_ids = pane_ids()
        sock_path = self.find_socket()
        if sock_path is None:
            return False

        request = {
            "id": 1,
            "method": "events.subscribe",
            "params": {
                "subscriptions": [
                    {"type": "pane.agent_status_changed", "pane_id": pid}
                    for pid in pane_ids
                ]
                + [{"type": "pane.exited"}]
            },
        }
        payload = (json.dumps(request) + "\n").encode("utf-8")

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(0.5)
            sock.connect(str(sock_path))
            sock.sendall(payload)

            buffer = bytearray()
            while not stop_event.is_set():
                try:
                    chunk = sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    continue
                if not chunk:
                    return stop_event.is_set()

                buffer.extend(chunk)
                while b"\n" in buffer:
                    raw_line, _, rest = buffer.partition(b"\n")
                    buffer = bytearray(rest)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError:
                        return False
                    if not isinstance(message, dict):
                        return False
                    if "error" in message:
                        return False
                    if message.get("id") == 1 and "result" in message:
                        continue
                    on_event(message)
            return True
        except OSError:
            return False
        finally:
            try:
                sock.close()
            except OSError:
                pass


class HerdrAppBackend(HerdrBackend):
    """Backend driving `herdr-app` (window/space/pane) and `hc` (terminal/agent), with headless `hc` doc fallback."""

    name = "app"
    DOC_NAME = "herdr-app"

    def __init__(
        self,
        app_binary: str = "herdr-app",
        hc_binary: str = "hc",
        git_binary: str = "git",
        metadata_path: str | Path | None = None,
        machine: str | None = None,
    ) -> None:
        self.app_binary = app_binary
        self.hc_binary = hc_binary
        self.git_binary = git_binary
        self._metadata_path = Path(metadata_path).expanduser() if metadata_path is not None else None
        self.machine = machine.strip() if isinstance(machine, str) and machine.strip() else None

    def _metadata_file(self) -> Path:
        if self._metadata_path is not None:
            return self._metadata_path
        app_home = os.environ.get("HERDR_APP_HOME", "").strip()
        base = Path(app_home).expanduser() if app_home else (Path.home() / ".config" / "herdr-app")
        return base / "workspace-metadata" / "spaces.json"

    def _update_metadata_store(
        self,
        mutator: Callable[[dict[str, Any], int], Any],
    ) -> tuple[Path, Any]:
        meta_path = self._metadata_file()
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = meta_path.with_name("spaces.lock")
        now_ms = int(time.time() * 1000)

        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                data: dict[str, Any] = {"version": 1, "workspaces": {}}
                if meta_path.is_file():
                    try:
                        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("workspaces"), dict):
                            data = {
                                "version": 1,
                                "workspaces": dict(loaded["workspaces"]),
                            }
                    except (OSError, ValueError):
                        data = {"version": 1, "workspaces": {}}

                workspaces = data["workspaces"]
                for ws_id in list(workspaces.keys()):
                    ws_entry = workspaces.get(ws_id)
                    if not isinstance(ws_entry, dict) or not isinstance(ws_entry.get("sources"), dict):
                        del workspaces[ws_id]
                        continue
                    sources = ws_entry["sources"]
                    for src_name in list(sources.keys()):
                        src_entry = sources.get(src_name)
                        if not isinstance(src_entry, dict):
                            del sources[src_name]
                            continue
                        exp = src_entry.get("expires_at_ms")
                        if isinstance(exp, (int, float)) and exp <= now_ms:
                            del sources[src_name]
                            continue
                        toks = src_entry.get("tokens")
                        if not isinstance(toks, dict) or not toks:
                            del sources[src_name]
                    if not sources:
                        del workspaces[ws_id]

                outcome = mutator(workspaces, now_ms)

                fd, tmp_name = tempfile.mkstemp(
                    dir=str(meta_path.parent),
                    prefix=f".{meta_path.name}.",
                    suffix=".tmp",
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                        json.dump(data, tmp_file, indent=2, sort_keys=True)
                        tmp_file.write("\n")
                    os.replace(tmp_name, meta_path)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
                return meta_path, outcome
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _app(self, args: list[str], *, timeout: float | None = 30.0) -> dict[str, Any]:
        parsed = run_cli([self.app_binary, *args], timeout=timeout, parse_json=True)
        return parsed if isinstance(parsed, dict) else {"raw": parsed}

    def _app_do(
        self,
        cmd: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        args = ["do", cmd]
        if payload is not None:
            args.append(json.dumps(payload))
        return self._app(args, timeout=timeout)

    def _hc(
        self,
        args: list[str],
        *,
        timeout: float | None = 30.0,
        parse_json: bool = True,
    ) -> Any:
        return run_cli([self.hc_binary, *args], timeout=timeout, parse_json=parse_json)

    def _hc_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        req_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {"client": "factory-ctl"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}),
        ]
        try:
            proc = subprocess.run(
                [self.hc_binary, "connect"],
                input="\n".join(req_lines) + "\n",
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise HerdrError(f"{self.hc_binary} binary not found: {self.hc_binary}", returncode=127, stderr=str(exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise HerdrError(f"{self.hc_binary} connect ({method}) timed out after {timeout}s", returncode=124) from exc

        responses: dict[Any, dict[str, Any]] = {}
        for line in (proc.stdout or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "id" in parsed:
                responses[parsed["id"]] = parsed

        reply = responses.get(2)
        if reply is None:
            detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
            raise HerdrError(f"hc connect {method} failed: {detail}", returncode=proc.returncode or 1, stderr=proc.stderr or "")
        if "error" in reply and reply["error"] is not None:
            err = reply["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise HerdrError(f"hc rpc {method} error: {msg}", returncode=1, stderr=json.dumps(err))
        result = reply.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def _hc_doc_get(self, name: str = DOC_NAME) -> tuple[dict[str, Any], int]:
        params: dict[str, Any] = {"name": name}
        if self.machine:
            params["on"] = self.machine
        res = self._hc_rpc("doc.get", params)
        val = res.get("value")
        version = int(res.get("version") or 0)
        if isinstance(val, dict):
            doc = dict(val)
            if not isinstance(doc.get("spaces"), list):
                doc["spaces"] = []
            return doc, version
        return {"spaces": []}, version

    def _hc_doc_mutate(
        self,
        mutator: Callable[[dict[str, Any]], T],
        *,
        name: str = DOC_NAME,
        retries: int = 4,
    ) -> T:
        last_exc: HerdrError | None = None
        for _ in range(max(1, retries)):
            doc, version = self._hc_doc_get(name=name)
            outcome = mutator(doc)
            params: dict[str, Any] = {"name": name, "value": doc, "version": version}
            if self.machine:
                params["on"] = self.machine
            try:
                self._hc_rpc("doc.set", params)
                return outcome
            except HerdrError as exc:
                last_exc = exc
                err_l = f"{exc} {exc.stderr}".lower()
                if "version" in err_l or "conflict" in err_l or "stale" in err_l:
                    continue
                raise
        raise last_exc or HerdrError(f"hc doc.set {name} exhausted retries")

    def _hc_run_shell(self, cwd: str | None, *, space_id: str, tab_id: str) -> str:
        local_sp = _strip_machine_prefix(space_id, self.machine)
        local_tb = _strip_machine_prefix(tab_id, self.machine)
        cmd = [
            "run",
            "--bg",
            "--keep",
            "--no-parent",
            "--no-notify",
            "--json",
            "--label",
            f"herdr.space={local_sp}",
            "--label",
            f"herdr.tab={local_tb}",
        ]
        if self.machine:
            cmd.extend(["--on", self.machine])
        if cwd:
            cmd.extend(["--cwd", cwd])
        raw = unwrap_result(self._hc(cmd))
        term_obj = raw.get("terminal")
        addr = raw.get("address") or (term_obj.get("address") if isinstance(term_obj, dict) else None)
        if not isinstance(addr, str) or not addr:
            raise HerdrError(f"hc run did not return terminal address: {raw}")
        return _strip_machine_prefix(addr, self.machine)

    def _hc_ls_spaces(self) -> list[dict[str, Any]]:
        doc, _ = self._hc_doc_get()
        term_meta: dict[str, dict[str, Any]] = {}
        try:
            ls_res = self._hc(["ls", "--json"], timeout=5.0)
            terminals = ls_res.get("terminals") if isinstance(ls_res, dict) else None
            if isinstance(terminals, list):
                for item in terminals:
                    if not isinstance(item, dict):
                        continue
                    addr = item.get("address")
                    if not isinstance(addr, str) or not addr:
                        continue
                    term_meta[addr] = item
        except HerdrError:
            pass

        spaces_out: list[dict[str, Any]] = []
        for sp in doc.get("spaces") or []:
            if not isinstance(sp, dict):
                continue
            raw_sp_id = str(sp.get("id") or "")
            sp_id = _qualify_machine_id(raw_sp_id, self.machine)
            tabs_out: list[dict[str, Any]] = []
            for tab_idx, tb in enumerate(sp.get("tabs") or []):
                if not isinstance(tb, dict):
                    continue
                raw_tb_id = str(tb.get("id") or "")
                tb_id = _qualify_machine_id(raw_tb_id, self.machine)
                terms_out: list[dict[str, Any]] = []
                for block in _collect_doc_panes(tb.get("root")):
                    raw_pane = str(block.get("pane") or "")
                    raw_term = str(block.get("terminal") or "")
                    q_pane = _qualify_machine_id(raw_pane, self.machine)
                    q_term = _qualify_machine_id(raw_term, self.machine)
                    t_info = term_meta.get(q_term) or term_meta.get(raw_term) or {}
                    labels = t_info.get("labels") if isinstance(t_info.get("labels"), dict) else {}
                    status, status_kind, status_msg = _extract_hc_status_details(t_info.get("status"))
                    name = block.get("name") or labels.get("factory.agent") or t_info.get("name")
                    raw_agent = t_info.get("agent")
                    is_bare_shell = (
                        status is None
                        and isinstance(raw_agent, str)
                        and raw_agent.strip().lower() in _SHELL_PROCESS_NAMES
                    )
                    app_kind = None if is_bare_shell else (labels.get("factory.kind") or raw_agent)
                    if t_info.get("state") == "finished":
                        app_kind = None
                        status = None
                        status_kind = None
                        status_msg = None
                    terms_out.append(
                        {
                            "terminal": q_term,
                            "pane": q_pane,
                            "status": status,
                            "status_kind": status_kind,
                            "status_msg": status_msg,
                            "app": app_kind,
                            "name": name,
                            "sub_agents": [],
                        }
                    )
                tabs_out.append(
                    {
                        "id": tb_id,
                        "name": tb.get("name") or str(tab_idx + 1),
                        "active": tab_idx == 0,
                        "settled": False,
                        "terminals": terms_out,
                    }
                )
            spaces_out.append(
                {
                    "id": sp_id,
                    "name": sp.get("name") or "",
                    "folder": sp.get("folder") or "",
                    "machine": self.machine,
                    "active": False,
                    "tabs": tabs_out,
                }
            )
        return spaces_out

    def _ls_spaces(self) -> list[dict[str, Any]]:
        try:
            data = self._app(["ls"])
            spaces = data.get("spaces", [])
            if not isinstance(spaces, list):
                return []
            filtered: list[dict[str, Any]] = []
            for sp in spaces:
                if not isinstance(sp, dict):
                    continue
                sp_machine = sp.get("machine")
                norm_machine = sp_machine.strip() if isinstance(sp_machine, str) and sp_machine.strip() else None
                if norm_machine == self.machine:
                    filtered.append(sp)
            return filtered
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            return self._hc_ls_spaces()

    def _flatten_panes(
        self,
        spaces: list[dict[str, Any]] | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        source_spaces = self._ls_spaces() if spaces is None else spaces
        panes: list[dict[str, Any]] = []
        for sp in source_spaces:
            sp_id = sp.get("id")
            if workspace_id and sp_id != workspace_id:
                continue
            tabs = sp.get("tabs") or []
            if not isinstance(tabs, list):
                continue
            for tab in tabs:
                if not isinstance(tab, dict):
                    continue
                tab_id = tab.get("id")
                terminals = tab.get("terminals") or []
                if not isinstance(terminals, list):
                    continue
                for term in terminals:
                    if not isinstance(term, dict):
                        continue
                    pane_id = term.get("pane")
                    term_id = term.get("terminal")
                    name = term.get("name")
                    app = term.get("app")
                    status = term.get("status")
                    status_kind = term.get("status_kind")
                    status_msg = term.get("status_msg")
                    title = name if isinstance(name, str) and name else (app if isinstance(app, str) else "")
                    pane_entry: dict[str, Any] = {
                        "pane_id": pane_id,
                        "terminal_id": term_id,
                        "workspace_id": sp_id,
                        "tab_id": tab_id,
                        "name": name,
                        "agent": app,
                        "agent_status": status,
                        "status": status,
                        "terminal_title": title,
                        "terminal_title_stripped": title.strip(),
                    }
                    if status_kind:
                        pane_entry["status_kind"] = status_kind
                    if status_msg:
                        pane_entry["status_msg"] = status_msg
                    panes.append(pane_entry)
        return panes

    def _resolve_terminal(self, target: str) -> str:
        panes = self._flatten_panes()
        for pane in panes:
            if target in (pane.get("name"), pane.get("pane_id"), pane.get("terminal_id")):
                term_id = pane.get("terminal_id")
                if isinstance(term_id, str) and term_id:
                    return term_id
        try:
            res = self._hc(["ls", "--json", "--label", f"factory.agent={target}"], timeout=5.0)
            terminals = res.get("terminals") if isinstance(res, dict) else None
            if isinstance(terminals, list):
                for item in terminals:
                    if isinstance(item, dict):
                        state = str(item.get("state") or "").strip().lower()
                        if state in ("finished", "exited", "dead"):
                            continue
                        addr = item.get("address")
                        if not isinstance(addr, str) or not addr:
                            continue
                        if self.machine is None:
                            if "/" in addr:
                                continue
                        elif not addr.startswith(f"{self.machine}/"):
                            continue
                        return addr
        except HerdrError:
            pass
        return target

    def is_inside_herdr(self) -> bool:
        if os.environ.get("HC_TERMINAL_ID", "").strip():
            return True
        return os.environ.get("FACTORY_HERDR_ATTACH", "").strip() == "1"

    def can_read_agents(self) -> bool:
        return self.is_inside_herdr() or _probe_herdr_app(self.app_binary) or _probe_hc(self.hc_binary)

    def workspace_list(self) -> list[dict[str, Any]]:
        workspaces: list[dict[str, Any]] = []
        for idx, sp in enumerate(self._ls_spaces(), start=1):
            tabs = sp.get("tabs") if isinstance(sp.get("tabs"), list) else []
            pane_count = sum(
                len(tb.get("terminals") or [])
                for tb in tabs
                if isinstance(tb, dict) and isinstance(tb.get("terminals"), list)
            )
            active_tab_id: str | None = None
            for tb in tabs:
                if isinstance(tb, dict) and tb.get("active"):
                    active_tab_id = tb.get("id")
                    break
            if active_tab_id is None and tabs and isinstance(tabs[0], dict):
                active_tab_id = tabs[0].get("id")
            name = sp.get("name")
            workspaces.append(
                {
                    "workspace_id": sp.get("id"),
                    "number": idx,
                    "label": name,
                    "name": name,
                    "focused": bool(sp.get("active")),
                    "pane_count": pane_count,
                    "tab_count": len(tabs),
                    "active_tab_id": active_tab_id,
                    "folder": sp.get("folder"),
                }
            )
        return workspaces

    def workspace_create(
        self,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name, "focus": focus}
        if cwd is not None:
            payload["folder"] = cwd
        if self.machine is not None:
            payload["machine"] = self.machine
        try:
            raw = unwrap_result(self._app_do("space.new", payload))
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            return self._hc_workspace_create(name=name, cwd=cwd, focus=focus)
        sp_id = raw.get("space") or raw.get("space_id") or raw.get("workspace_id")
        tab_id = raw.get("tab") or raw.get("tab_id")
        pane_id = raw.get("pane") or raw.get("pane_id")
        term_id = raw.get("terminal") or raw.get("terminal_id")

        if not sp_id or not pane_id:
            for sp in self._ls_spaces():
                matched = (sp_id is not None and sp.get("id") == sp_id) or (
                    sp_id is None and sp.get("name") == name
                )
                if not matched and term_id is not None:
                    for tb in sp.get("tabs") or []:
                        if isinstance(tb, dict) and any(
                            isinstance(t, dict) and t.get("terminal") == term_id
                            for t in (tb.get("terminals") or [])
                        ):
                            matched = True
                            break
                if matched:
                    sp_id = sp_id or sp.get("id")
                    for tb in sp.get("tabs") or []:
                        if not isinstance(tb, dict):
                            continue
                        tab_id = tab_id or tb.get("id")
                        for term in tb.get("terminals") or []:
                            if not isinstance(term, dict):
                                continue
                            if term_id is not None and term.get("terminal") != term_id:
                                continue
                            pane_id = pane_id or term.get("pane")
                            term_id = term_id or term.get("terminal")
                            break
                        if pane_id:
                            break
                    break

        return {
            "type": "workspace_created",
            "workspace": {
                "workspace_id": sp_id,
                "label": name,
                "focused": focus,
            },
            "workspace_id": sp_id,
            "root_pane": {
                "pane_id": pane_id,
                "terminal_id": term_id,
                "workspace_id": sp_id,
                "tab_id": tab_id,
                "cwd": cwd,
            },
            "pane_id": pane_id,
            "terminal_id": term_id,
        }

    def _hc_workspace_create(
        self,
        *,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        raw_sp_id = f"sp{uuid.uuid4().hex}"
        raw_tab_id = f"tb{uuid.uuid4().hex}"
        raw_pane_id = f"p{uuid.uuid4().hex}"
        raw_term_id = self._hc_run_shell(cwd, space_id=raw_sp_id, tab_id=raw_tab_id)
        folder = cwd or ("" if self.machine else str(Path.home()))

        def _append(doc: dict[str, Any]) -> None:
            spaces_list = [
                sp
                for sp in (doc.get("spaces") or [])
                if not (isinstance(sp, dict) and sp.get("id") == raw_sp_id)
            ]
            spaces_list.append(
                {
                    "id": raw_sp_id,
                    "name": name,
                    "folder": folder,
                    "tabs": [
                        {
                            "id": raw_tab_id,
                            "name": "",
                            "root": {
                                "type": "block",
                                "id": raw_pane_id,
                                "content": {"terminal": raw_term_id},
                            },
                        }
                    ],
                }
            )
            doc["spaces"] = spaces_list

        self._hc_doc_mutate(_append)
        sp_id = _qualify_machine_id(raw_sp_id, self.machine)
        tab_id = _qualify_machine_id(raw_tab_id, self.machine)
        pane_id = _qualify_machine_id(raw_pane_id, self.machine)
        term_id = _qualify_machine_id(raw_term_id, self.machine)
        return {
            "type": "workspace_created",
            "workspace": {
                "workspace_id": sp_id,
                "label": name,
                "focused": focus,
            },
            "workspace_id": sp_id,
            "root_pane": {
                "pane_id": pane_id,
                "terminal_id": term_id,
                "workspace_id": sp_id,
                "tab_id": tab_id,
                "cwd": cwd,
            },
            "pane_id": pane_id,
            "terminal_id": term_id,
        }

    def workspace_focus(self, workspace_id: str) -> dict[str, Any]:
        try:
            return unwrap_result(self._app_do("space.select", {"id": workspace_id}))
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            return {"type": "workspace_focused", "workspace_id": workspace_id, "headless": True}

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        try:
            result = unwrap_result(self._app_do("space.close", {"id": workspace_id, "confirmed": True}))
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            target_id = _strip_machine_prefix(workspace_id, self.machine)

            def _remove(doc: dict[str, Any]) -> list[str]:
                spaces_list = doc.get("spaces") or []
                terms_to_kill: list[str] = []
                kept: list[Any] = []
                for sp in spaces_list:
                    if isinstance(sp, dict) and sp.get("id") == target_id:
                        for tb in sp.get("tabs") or []:
                            if isinstance(tb, dict):
                                for blk in _collect_doc_panes(tb.get("root")):
                                    tid = blk.get("terminal")
                                    if isinstance(tid, str) and tid:
                                        terms_to_kill.append(_qualify_machine_id(tid, self.machine))
                    else:
                        kept.append(sp)
                doc["spaces"] = kept
                return terms_to_kill

            killed_terms = self._hc_doc_mutate(_remove)
            for tid in killed_terms:
                try:
                    self._hc(["kill", tid], parse_json=False, timeout=5.0)
                except HerdrError:
                    pass
            result = {"type": "empty", "workspace_id": workspace_id, "headless": True}
        try:
            def _remove_ws(workspaces: dict[str, Any], _now_ms: int) -> None:
                workspaces.pop(workspace_id, None)

            self._update_metadata_store(_remove_ws)
        except Exception:
            pass
        return result

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        try:
            self._app_do("space.move", {"id": workspace_id, "index": int(insert_index) + 1})
            return True
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                return False
            target_id = _strip_machine_prefix(workspace_id, self.machine)
            try:
                def _reorder(doc: dict[str, Any]) -> bool:
                    spaces_list = doc.get("spaces")
                    if not isinstance(spaces_list, list):
                        return False
                    found_idx = next(
                        (i for i, sp in enumerate(spaces_list) if isinstance(sp, dict) and sp.get("id") == target_id),
                        None,
                    )
                    if found_idx is None:
                        return False
                    item = spaces_list.pop(found_idx)
                    dest = max(0, min(int(insert_index), len(spaces_list)))
                    spaces_list.insert(dest, item)
                    return True

                return bool(self._hc_doc_mutate(_reorder))
            except HerdrError:
                return False

    def workspace_report_metadata(
        self,
        workspace_id: str,
        *,
        source: str = "factory-ctl",
        tokens: dict[str, str] | None = None,
        clear_tokens: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        def _apply(workspaces: dict[str, Any], now_ms: int) -> dict[str, str]:
            ws_entry = workspaces.get(workspace_id)
            if not isinstance(ws_entry, dict) or not isinstance(ws_entry.get("sources"), dict):
                ws_entry = {"sources": {}}
                workspaces[workspace_id] = ws_entry
            sources: dict[str, Any] = ws_entry["sources"]

            if ttl_ms is not None and ttl_ms <= 0:
                sources.pop(source, None)
                if not sources:
                    workspaces.pop(workspace_id, None)
                return {}

            existing = sources.get(source)
            existing_tokens = (
                dict(existing.get("tokens"))
                if isinstance(existing, dict) and isinstance(existing.get("tokens"), dict)
                else {}
            )
            active_tokens: dict[str, str] = {
                str(k): str(v)
                for k, v in existing_tokens.items()
                if isinstance(k, str) and v is not None and str(v) != ""
            }

            for key in clear_tokens or []:
                active_tokens.pop(str(key), None)

            for key, value in (tokens or {}).items():
                key_str = str(key)
                val_str = "" if value is None else str(value)
                if val_str:
                    active_tokens[key_str] = val_str
                else:
                    active_tokens.pop(key_str, None)

            if not active_tokens:
                sources.pop(source, None)
                if not sources:
                    workspaces.pop(workspace_id, None)
                return {}

            expires_at_ms = now_ms + int(ttl_ms) if ttl_ms is not None else None
            sources[source] = {
                "tokens": dict(active_tokens),
                "updated_at_ms": now_ms,
                "expires_at_ms": expires_at_ms,
            }
            return dict(active_tokens)

        meta_path, active_tokens = self._update_metadata_store(_apply)
        return {
            "supported": True,
            "workspace_id": workspace_id,
            "source": source,
            "tokens": active_tokens,
            "path": str(meta_path),
        }

    def _default_worktree_path(self, cwd: str, branch: str) -> Path:
        repo_name = Path(cwd).expanduser().resolve().name
        sanitized_branch = branch.replace("/", "-")
        return Path.home() / ".herdr" / "worktrees" / repo_name / sanitized_branch

    def _find_git_worktree_for_branch(self, cwd: str, branch: str) -> Path | None:
        try:
            output = run_cli(
                [self.git_binary, "-C", cwd, "worktree", "list", "--porcelain"],
                parse_json=False,
            )
        except HerdrError:
            return None
        current_path: str | None = None
        target_ref = f"refs/heads/{branch}"
        for line in str(output).splitlines():
            if line.startswith("worktree "):
                current_path = line.split(" ", 1)[1].strip()
            elif line.startswith("branch ") and current_path is not None:
                ref = line.split(" ", 1)[1].strip()
                if ref == target_ref or ref == branch:
                    return Path(current_path)
            elif not line.strip():
                current_path = None
        return None

    def worktree_create(
        self,
        cwd: str,
        branch: str,
        base: str | None = None,
        label: str | None = None,
        path: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        wt_path = Path(path).expanduser() if path is not None else self._default_worktree_path(cwd, branch)
        if not wt_path.exists():
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            ref_check = subprocess.run(
                [self.git_binary, "-C", cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if ref_check.returncode == 0:
                git_args = [self.git_binary, "-C", cwd, "worktree", "add", str(wt_path), branch]
            else:
                git_args = [self.git_binary, "-C", cwd, "worktree", "add", "-b", branch, str(wt_path)]
                if base is not None:
                    git_args.append(base)
            run_cli(git_args, parse_json=False)

        result = self.workspace_create(name=label or branch, cwd=str(wt_path), focus=focus)
        result["type"] = "worktree_created"
        result["path"] = str(wt_path)
        return result

    def worktree_open(
        self,
        cwd: str,
        path: str | None = None,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        if path is not None:
            wt_path = Path(path).expanduser()
        elif branch is not None:
            wt_path = self._find_git_worktree_for_branch(cwd, branch) or self._default_worktree_path(cwd, branch)
        else:
            raise ValueError("worktree_open requires either path or branch")

        try:
            target_resolved = wt_path.resolve()
        except OSError:
            target_resolved = wt_path

        for sp in self._ls_spaces():
            folder = sp.get("folder")
            folder_matches = False
            if isinstance(folder, str) and folder:
                try:
                    folder_matches = Path(folder).expanduser().resolve() == target_resolved
                except OSError:
                    folder_matches = folder == str(wt_path)
            label_matches = bool(label and sp.get("name") == label)
            if not (folder_matches or label_matches):
                continue

            sp_id = sp.get("id")
            if focus and isinstance(sp_id, str) and sp_id:
                self.workspace_focus(sp_id)

            tab_id: str | None = None
            pane_id: str | None = None
            term_id: str | None = None
            for tb in sp.get("tabs") or []:
                if not isinstance(tb, dict):
                    continue
                tab_id = tab_id or tb.get("id")
                for term in tb.get("terminals") or []:
                    if isinstance(term, dict):
                        pane_id = term.get("pane")
                        term_id = term.get("terminal")
                        break
                if pane_id:
                    break

            return {
                "type": "worktree_opened",
                "workspace": {
                    "workspace_id": sp_id,
                    "label": sp.get("name") or label or branch or wt_path.name,
                    "focused": focus or bool(sp.get("active")),
                },
                "workspace_id": sp_id,
                "root_pane": {
                    "pane_id": pane_id,
                    "terminal_id": term_id,
                    "workspace_id": sp_id,
                    "tab_id": tab_id,
                    "cwd": str(wt_path),
                },
                "pane_id": pane_id,
                "terminal_id": term_id,
                "path": str(wt_path),
            }

        result = self.workspace_create(name=label or branch or wt_path.name, cwd=str(wt_path), focus=focus)
        result["type"] = "worktree_opened"
        result["path"] = str(wt_path)
        return result

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        panes = self._flatten_panes(workspace_id=workspace_id)
        if workspace_id:
            for pane in panes:
                if pane.get("terminal_title"):
                    continue
                term_id = pane.get("terminal_id")
                if not isinstance(term_id, str) or not term_id:
                    continue
                try:
                    raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
                except HerdrError:
                    continue
                title = raw.get("title")
                if isinstance(title, str) and title:
                    pane["terminal_title"] = title
                    pane["terminal_title_stripped"] = title.strip()
        return panes

    def pane_split(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        """Split a pane via herdr-app; cwd is applied with a best-effort shell `cd` because `pane.split` has no folder argument."""
        if direction not in ("right", "down"):
            raise ValueError(f"Unsupported split direction: {direction!r}")
        try:
            raw = unwrap_result(self._app_do("pane.split", {"direction": direction, "pane": pane_id}))
            new_pane = raw.get("pane") or raw.get("pane_id")
            new_term = raw.get("terminal") or raw.get("terminal_id")
            if isinstance(new_term, str) and new_term and cwd:
                try:
                    self._hc(["send", "--json", str(new_term), f"cd -- {shlex.quote(str(cwd))}"])
                except HerdrError:
                    pass
            if focus and isinstance(new_pane, str) and new_pane:
                self._app_do("pane.focus", {"pane": new_pane})
            return {
                "pane": {
                    "pane_id": new_pane,
                    "terminal_id": new_term,
                },
                "pane_id": new_pane,
                "terminal_id": new_term,
            }
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            return self._hc_pane_split(pane_id, direction=direction, cwd=cwd)

    def _hc_pane_split(
        self,
        pane_id: str,
        *,
        direction: str = "right",
        cwd: str | None = None,
    ) -> dict[str, Any]:
        target_pane = _strip_machine_prefix(pane_id, self.machine)
        doc, _ = self._hc_doc_get()
        found_sp_id: str | None = None
        found_tb_id: str | None = None
        found_folder: str | None = None
        for sp in doc.get("spaces") or []:
            if not isinstance(sp, dict):
                continue
            for tb in sp.get("tabs") or []:
                if not isinstance(tb, dict):
                    continue
                if any(b.get("pane") == target_pane for b in _collect_doc_panes(tb.get("root"))):
                    found_sp_id = str(sp.get("id") or "")
                    found_tb_id = str(tb.get("id") or "")
                    found_folder = str(sp.get("folder") or "") or None
                    break
            if found_sp_id:
                break
        if not found_sp_id or not found_tb_id:
            raise HerdrError(f"pane_not_found in herdr-core layout: {pane_id}")

        raw_new_pane = f"p{uuid.uuid4().hex}"
        raw_new_term = self._hc_run_shell(cwd or found_folder, space_id=found_sp_id, tab_id=found_tb_id)
        new_block = {
            "type": "block",
            "id": raw_new_pane,
            "content": {"terminal": raw_new_term},
        }
        split_type = "row" if direction == "right" else "column"

        def _mutate(d: dict[str, Any]) -> bool:
            for sp in d.get("spaces") or []:
                if not isinstance(sp, dict) or sp.get("id") != found_sp_id:
                    continue
                for tb in sp.get("tabs") or []:
                    if not isinstance(tb, dict) or tb.get("id") != found_tb_id:
                        continue
                    updated, matched = _split_doc_node(tb.get("root"), target_pane, new_block, split_type)
                    if matched:
                        tb["root"] = updated
                        return True
            return False

        if not self._hc_doc_mutate(_mutate):
            raise HerdrError(f"failed to split pane {pane_id} in herdr-core layout")
        new_pane = _qualify_machine_id(raw_new_pane, self.machine)
        new_term = _qualify_machine_id(raw_new_term, self.machine)
        return {
            "pane": {
                "pane_id": new_pane,
                "terminal_id": new_term,
            },
            "pane_id": new_pane,
            "terminal_id": new_term,
        }

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        term_id = self._resolve_terminal(pane_id)
        res = retry_on_transient(
            lambda: self._hc(["send", "--json", term_id, command]),
            retries=5,
            delay_s=0.3,
            is_transient=_is_app_transient_error,
            exhaustion_msg=f"hc send to {term_id} exhausted retries",
        )
        return {
            "type": "pane_ran",
            "pane_id": pane_id,
            "terminal_id": term_id,
            "command": command,
            "result": unwrap_result(res),
        }

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        try:
            return unwrap_result(self._app_do("pane.close", {"pane": pane_id}))
        except HerdrError as exc:
            if not _is_app_window_unavailable(exc):
                raise
            target_pane = _strip_machine_prefix(pane_id, self.machine)

            def _remove(doc: dict[str, Any]) -> str | None:
                removed_term: str | None = None
                kept_spaces: list[Any] = []
                for sp in doc.get("spaces") or []:
                    if not isinstance(sp, dict):
                        continue
                    kept_tabs: list[Any] = []
                    for tb in sp.get("tabs") or []:
                        if not isinstance(tb, dict):
                            continue
                        updated, term_id, matched = _remove_doc_node(tb.get("root"), target_pane)
                        if matched and term_id:
                            removed_term = term_id
                        if updated is not None:
                            tb["root"] = updated
                            kept_tabs.append(tb)
                    if kept_tabs:
                        sp["tabs"] = kept_tabs
                        kept_spaces.append(sp)
                doc["spaces"] = kept_spaces
                return removed_term

            term_id = self._hc_doc_mutate(_remove)
            if term_id:
                try:
                    self._hc(["kill", _qualify_machine_id(term_id, self.machine)], parse_json=False, timeout=5.0)
                except HerdrError:
                    pass
            return {"type": "pane_closed", "pane_id": pane_id, "headless": True}

    def pane_is_shell(self, pane_id: str) -> bool:
        term_id = self._resolve_terminal(pane_id)
        if not term_id:
            return False
        try:
            raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
        except HerdrError:
            return False
        if not isinstance(raw, dict):
            return False
        if raw.get("state") == "finished":
            return False
        if _extract_hc_status(raw.get("status")) is not None:
            return False
        if raw.get("foreground") is not None:
            return _is_shell_foreground(raw)
        agent_name = raw.get("agent")
        if isinstance(agent_name, str) and agent_name.strip():
            if Path(agent_name.strip()).name.lower() in _SHELL_PROCESS_NAMES:
                return True
        argv = raw.get("argv")
        if isinstance(argv, list) and argv and isinstance(argv[0], str) and argv[0].strip():
            return Path(argv[0].strip()).name.lower() in _SHELL_PROCESS_NAMES
        return False

    def pane_set_label(self, pane_id: str, key: str, value: str) -> bool:
        term_id = self._resolve_terminal(pane_id)
        if not term_id or not key:
            return False
        try:
            self._hc(["label", term_id, f"{key}={value}"], parse_json=False, timeout=5.0)
            return True
        except HerdrError:
            return False

    def stop_pane_agent(self, pane_id: str, timeout_s: float = 5.0) -> bool:
        term_id = self._resolve_terminal(pane_id)
        if not term_id:
            return False
        if self.pane_is_shell(pane_id):
            return True
        try:
            raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
        except HerdrError:
            return False
        if not isinstance(raw, dict) or raw.get("state") == "finished":
            return False

        shell_pid = raw.get("pid")
        fg = raw.get("foreground")
        fg_pid = fg.get("pid") if isinstance(fg, Mapping) else None
        fg_name = _foreground_process_name(raw)
        wait_limit = max(0.5, float(timeout_s))
        deadline = time.monotonic() + wait_limit

        if (
            self.machine is None
            and isinstance(fg_pid, int)
            and fg_pid > 0
            and fg_pid != shell_pid
            and fg_name not in _SHELL_PROCESS_NAMES
        ):
            try:
                os.kill(fg_pid, signal.SIGTERM)
            except ProcessLookupError:
                return self.pane_is_shell(pane_id)
            except OSError:
                return False
            kill_after = time.monotonic() + wait_limit * 0.6
            killed = False
            while time.monotonic() < deadline:
                if self.pane_is_shell(pane_id):
                    return True
                if not killed and time.monotonic() >= kill_after:
                    try:
                        os.kill(fg_pid, signal.SIGKILL)
                    except OSError:
                        pass
                    killed = True
                time.sleep(0.2)
            return self.pane_is_shell(pane_id)

        try:
            self._hc(["keys", term_id, "ctrl+c", "ctrl+c"], parse_json=False, timeout=5.0)
        except HerdrError:
            return False
        while time.monotonic() < deadline:
            if self.pane_is_shell(pane_id):
                return True
            time.sleep(0.2)
        return self.pane_is_shell(pane_id)

    def _apply_hc_terminal_details(self, target: dict[str, Any], raw: Mapping[str, Any]) -> None:
        labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
        if labels:
            target["labels"] = dict(labels)
        if "foreground" in raw:
            target["foreground"] = raw.get("foreground")
        if not target.get("name"):
            label_name = labels.get("factory.agent") or raw.get("name")
            if isinstance(label_name, str) and label_name:
                target["name"] = label_name
        if not target.get("agent"):
            kind = labels.get("factory.kind") or raw.get("agent")
            if isinstance(kind, str) and kind:
                target["agent"] = kind
        if not target.get("agent_status"):
            st = _extract_hc_status(raw.get("status"))
            if st:
                target["agent_status"] = st
                target["status"] = st
        if self.machine is None and _foreground_process_name(raw) in _AGY_PROCESS_NAMES:
            fg = raw.get("foreground")
            fg_pid = fg.get("pid") if isinstance(fg, Mapping) else None
            if isinstance(fg_pid, int) and fg_pid > 0:
                sid = discover_agy_session_for_pid(fg_pid)
                if sid:
                    target["agent_session"] = {"kind": "id", "value": sid}

    def _enrich_agent_pane(self, pane: dict[str, Any], raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
        enriched = dict(pane)
        term_id = enriched.get("terminal_id")
        if raw is not None:
            self._apply_hc_terminal_details(enriched, raw)
            st, st_kind, st_msg = _extract_hc_status_details(raw.get("status"))
            if st_kind and not enriched.get("status_kind"):
                enriched["status_kind"] = st_kind
            if st_msg and not enriched.get("status_msg"):
                enriched["status_msg"] = st_msg
            return enriched
        needs_name = not enriched.get("name")
        needs_blocked_detail = (
            str(enriched.get("agent_status") or "").strip().lower() == "blocked"
            and not enriched.get("status_kind")
        )
        if (needs_name or needs_blocked_detail) and isinstance(term_id, str) and term_id:
            try:
                hc_raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
                if isinstance(hc_raw, dict):
                    self._apply_hc_terminal_details(enriched, hc_raw)
                    st, st_kind, st_msg = _extract_hc_status_details(hc_raw.get("status"))
                    if st_kind and not enriched.get("status_kind"):
                        enriched["status_kind"] = st_kind
                    if st_msg and not enriched.get("status_msg"):
                        enriched["status_msg"] = st_msg
            except HerdrError:
                pass
        return enriched

    def agent_list(self) -> list[dict[str, Any]]:
        agents: list[dict[str, Any]] = []
        for pane in self._flatten_panes():
            term_id = pane.get("terminal_id")
            if not term_id:
                continue
            app = pane.get("agent")
            status = pane.get("agent_status")
            norm_status = str(status or "").strip().lower()
            name = pane.get("name")
            if _is_shell_app(app) and norm_status not in _ACTIVE_AGENT_STATUSES:
                continue
            if not (app or status or name):
                continue
            if not status:
                try:
                    raw = unwrap_result(self._hc(["get", "--json", str(term_id)], timeout=5.0))
                except HerdrError:
                    continue
                if not isinstance(raw, dict):
                    continue
                if raw.get("state") == "finished":
                    continue
                hc_status = _extract_hc_status(raw.get("status"))
                if hc_status is None and (not raw.get("foreground") or _is_shell_foreground(raw)):
                    continue
                enriched = self._enrich_agent_pane(pane, raw=raw)
            else:
                enriched = self._enrich_agent_pane(pane)
            enriched_status = str(enriched.get("agent_status") or "").strip().lower()
            if _is_shell_app(enriched.get("agent")) and enriched_status not in _ACTIVE_AGENT_STATUSES:
                continue
            agents.append(enriched)
        return agents

    def agent_get(self, target: str) -> dict[str, Any]:
        term_id = self._resolve_terminal(target)
        raw = unwrap_result(self._hc(["get", "--json", term_id]))
        labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
        name = raw.get("name") or labels.get("factory.agent") or target
        agent_kind = labels.get("factory.kind") or raw.get("agent")
        status, status_kind, status_msg = _extract_hc_status_details(raw.get("status"))
        normalized = dict(raw)
        normalized.update(
            {
                "name": name,
                "terminal_id": raw.get("address") or term_id,
                "agent": agent_kind,
                "agent_status": status,
                "status": status,
                "labels": dict(labels),
                "foreground": raw.get("foreground"),
            }
        )
        if status_kind:
            normalized["status_kind"] = status_kind
        if status_msg:
            normalized["status_msg"] = status_msg
        if self.machine is None and _foreground_process_name(raw) in _AGY_PROCESS_NAMES:
            fg = raw.get("foreground")
            fg_pid = fg.get("pid") if isinstance(fg, Mapping) else None
            if isinstance(fg_pid, int) and fg_pid > 0:
                sid = discover_agy_session_for_pid(fg_pid)
                if sid:
                    normalized["agent_session"] = {"kind": "id", "value": sid}
        return normalized

    @staticmethod
    def _resolve_grace_seconds(explicit: float | None, env_var: str, default: float) -> float:
        if explicit is not None:
            return max(0.0, float(explicit))
        raw = os.environ.get(env_var)
        if raw is None or not raw.strip():
            return default
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return default

    def agy_bootstrap_status(
        self,
        target: str,
        *,
        require_model: bool = True,
        require_auto_mode: bool | None = None,
        expected_model: str | None = None,
    ) -> dict[str, Any]:
        """Return AGY cli-*.log bootstrap markers (experiments, model, and --mode auto activation)."""
        default_ready = {
            "ready": True,
            "experiments_refreshed": True,
            "model_propagated": True,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "not_requested",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "model_flag_network_induced": False,
            "network_timeouts": 0,
            "eligibility_errors": 0,
            "log_readable": False,
            "shared_log": False,
            "log_path": "",
            "excerpt": "",
        }
        if self.machine:
            return default_ready
        try:
            term_id = self._resolve_terminal(target)
            raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
        except HerdrError:
            return default_ready
        if not isinstance(raw, Mapping) or raw.get("state") == "finished":
            return default_ready
        agy_pid = _extract_agy_pid_from_hc_raw(raw)
        if agy_pid is None or not os.path.exists(f"/proc/{agy_pid}"):
            return default_ready
        fg_argv = _extract_agy_argv_from_hc_raw(raw)
        log_path = _resolve_agy_cli_log_path(agy_pid, argv=fg_argv)
        if log_path is None:
            return default_ready
        shared_hint = _is_agy_log_shared_in_proc(log_path, agy_pid)
        return _agy_log_bootstrap_status(
            log_path,
            require_model=require_model,
            require_auto_mode=require_auto_mode,
            expected_model=expected_model,
            expected_pid=agy_pid,
            shared_log_hint=shared_hint,
        )

    def is_agy_bootstrap_ready(
        self,
        target: str,
        *,
        require_model: bool = True,
        expected_model: str | None = None,
    ) -> bool:
        """Return True if a local AGY pane's cli-*.log shows model propagation, experiment refresh, and active auto mode."""
        return bool(
            self.agy_bootstrap_status(
                target,
                require_model=require_model,
                expected_model=expected_model,
            )["ready"]
        )

    def _wait_for_agy_experiments_ready(
        self,
        name: str,
        term_id: str,
        initial_raw: Mapping[str, Any] | None,
        *,
        deadline: float,
        experiment_timeout_s: float | None = None,
        require_model: bool = False,
        expected_model: str | None = None,
    ) -> None:
        if not isinstance(initial_raw, Mapping):
            return
        if initial_raw.get("foreground") is None and initial_raw.get("pid") is None:
            return
        eff_timeout_s = self._resolve_grace_seconds(
            experiment_timeout_s,
            "FACTORY_AGY_EXPERIMENT_READY_TIMEOUT_SECONDS",
            20.0,
        )
        if eff_timeout_s <= 0:
            return
        now = time.monotonic()
        if self.machine:
            remote_grace_s = self._resolve_grace_seconds(
                experiment_timeout_s,
                "FACTORY_AGY_REMOTE_EXPERIMENT_GRACE_SECONDS",
                5.0,
            )
            if remote_grace_s <= 0:
                return
            remote_deadline = min(deadline, now + remote_grace_s)
            while time.monotonic() < remote_deadline:
                step = min(0.25, max(0.0, remote_deadline - time.monotonic()))
                if step > 0:
                    time.sleep(step)
                try:
                    raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
                except HerdrError:
                    return
                if not isinstance(raw, Mapping) or raw.get("state") == "finished":
                    return
                status, kind, _msg = _extract_hc_status_details(raw.get("status"))
                if status == "blocked" and str(kind or "").strip().lower() in ("permission", "trust"):
                    raise HerdrError(f"agent_not_ready: {name} blocked during startup")
            return

        exp_deadline = min(deadline, now + eff_timeout_s)
        discovery_s = self._resolve_grace_seconds(
            None,
            "FACTORY_AGY_LOG_DISCOVERY_TIMEOUT_SECONDS",
            6.0,
        )
        discovery_deadline = min(exp_deadline, now + discovery_s)
        raw: Mapping[str, Any] = initial_raw
        agy_pid: int | None = None
        log_path: Path | None = None

        while time.monotonic() < exp_deadline:
            if log_path is None:
                cand_pid = _extract_agy_pid_from_hc_raw(raw)
                if cand_pid is not None:
                    agy_pid = cand_pid
                    fg_argv = _extract_agy_argv_from_hc_raw(raw)
                    log_path = _resolve_agy_cli_log_path(agy_pid, argv=fg_argv)
                    if log_path is None and not os.path.exists(f"/proc/{agy_pid}"):
                        return
                if log_path is None and time.monotonic() >= discovery_deadline:
                    return
            if log_path is not None:
                shared_hint = _is_agy_log_shared_in_proc(log_path, agy_pid) if agy_pid is not None else False
                st_poll = _agy_log_bootstrap_status(
                    log_path,
                    require_model=require_model,
                    expected_model=expected_model,
                    expected_pid=agy_pid,
                    shared_log_hint=shared_hint,
                )
                if st_poll["ready"]:
                    return
                if require_model and (st_poll.get("model_permanently_failed") or st_poll.get("model_mismatch")):
                    break
                if agy_pid is not None and not os.path.exists(f"/proc/{agy_pid}"):
                    return
            step = min(0.25, max(0.0, exp_deadline - time.monotonic()))
            if step <= 0:
                break
            time.sleep(step)
            try:
                polled = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
            except HerdrError:
                return
            if not isinstance(polled, Mapping) or polled.get("state") == "finished":
                return
            raw = polled
            status, kind, _msg = _extract_hc_status_details(raw.get("status"))
            if status == "blocked" and str(kind or "").strip().lower() in ("permission", "trust"):
                raise HerdrError(f"agent_not_ready: {name} blocked during startup")

        if log_path is None:
            cand_pid = _extract_agy_pid_from_hc_raw(raw)
            if cand_pid is not None:
                agy_pid = cand_pid
                fg_argv = _extract_agy_argv_from_hc_raw(raw)
                log_path = _resolve_agy_cli_log_path(agy_pid, argv=fg_argv)
        if log_path is not None and (agy_pid is None or os.path.exists(f"/proc/{agy_pid}")):
            shared_hint = _is_agy_log_shared_in_proc(log_path, agy_pid) if agy_pid is not None else False
            st = _agy_log_bootstrap_status(
                log_path,
                require_model=require_model,
                expected_model=expected_model,
                expected_pid=agy_pid,
                shared_log_hint=shared_hint,
            )
            if not st["ready"]:
                if st.get("model_mismatch"):
                    reason = (
                        f"model mismatch (expected={expected_model}, got={st.get('propagated_model_label')})"
                    )
                elif require_model and st.get("model_permanently_failed"):
                    reason = "model flag permanently failed"
                elif st["experiments_refreshed"] and st["auto_mode"] == "missing":
                    reason = "auto mode not active after experiment refresh"
                else:
                    reason = "model/experiments not ready"
                diag_parts: list[str] = []
                if st.get("model_resolution_errors"):
                    diag_parts.append(f"model_errors={st['model_resolution_errors']}")
                if st.get("network_timeouts"):
                    diag_parts.append(f"network_timeouts={st['network_timeouts']}")
                elif st.get("eligibility_errors"):
                    diag_parts.append(f"eligibility_errors={st['eligibility_errors']}")
                if st.get("model_permanently_failed") and st.get("model_flag_failed"):
                    diag_parts.append(f"model_flag_failed={st['model_flag_failed']}")
                if diag_parts:
                    reason = f"{reason} [{', '.join(diag_parts)}]"
                raise HerdrError(f"agent_not_ready: {name} agy bootstrap incomplete ({reason})")

    def _wait_for_agent_ready(
        self,
        name: str,
        term_id: str,
        timeout_ms: int,
        *,
        blocked_grace_s: float | None = None,
        non_genuine_blocked_grace_s: float | None = None,
        agent_kind: str = "",
        experiment_timeout_s: float | None = None,
        require_model: bool = False,
        expected_model: str | None = None,
    ) -> None:
        if timeout_ms <= 0:
            return
        eff_blocked_grace_s = self._resolve_grace_seconds(
            blocked_grace_s,
            "FACTORY_AGENT_START_BLOCKED_GRACE_SECONDS",
            2.0,
        )
        eff_non_genuine_grace_s = min(
            timeout_ms / 1000.0,
            self._resolve_grace_seconds(
                non_genuine_blocked_grace_s,
                "FACTORY_AGENT_START_NON_GENUINE_BLOCKED_GRACE_SECONDS",
                10.0,
            ),
        )
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        blocked_since: float | None = None
        while time.monotonic() < deadline:
            try:
                raw = unwrap_result(self._hc(["get", "--json", term_id], timeout=5.0))
            except HerdrError:
                return
            status, kind, _msg = _extract_hc_status_details(raw.get("status"))
            if status == "blocked":
                now = time.monotonic()
                if blocked_since is None:
                    blocked_since = now
                if now - blocked_since >= eff_blocked_grace_s:
                    if str(kind or "").strip().lower() in ("permission", "trust"):
                        raise HerdrError(f"agent_not_ready: {name} blocked during startup")
                    raw_out: Any = None
                    try:
                        raw_out = self._hc(["read", "--lines", "40", term_id], timeout=5.0, parse_json=False)
                    except Exception:
                        raw_out = None
                    if not isinstance(raw_out, str) or not raw_out.strip():
                        raise HerdrError(f"agent_not_ready: {name} blocked during startup")
                    blocked_summary = summarize_blocked_pane_output(raw_out, fallback="")
                    if blocked_summary:
                        raise HerdrError(
                            f"agent_not_ready: {name} blocked during startup ({blocked_summary[:120]})"
                        )
                    if now - blocked_since >= eff_non_genuine_grace_s:
                        raise HerdrError(f"agent_not_ready: {name} blocked during startup")
            elif status is not None:
                if str(agent_kind or "").strip().lower() == "agy":
                    self._wait_for_agy_experiments_ready(
                        name,
                        term_id,
                        raw,
                        deadline=deadline,
                        experiment_timeout_s=experiment_timeout_s,
                        require_model=require_model,
                        expected_model=expected_model,
                    )
                return
            else:
                blocked_since = None
            if raw.get("state") == "finished":
                return
            time.sleep(0.3)
        if blocked_since is not None:
            raise HerdrError(f"agent_not_ready: {name} blocked during startup")

    def agent_start(
        self,
        name: str,
        kind: str,
        pane_id: str,
        args: list[str] | None = None,
        timeout_ms: int = 30000,
        busy_retries: int = 10,
        busy_delay_s: float = 0.4,
    ) -> dict[str, Any]:
        term_id = self._resolve_terminal(pane_id)
        try:
            self._hc(["label", term_id, f"factory.agent={name}", f"factory.kind={kind}"], parse_json=False)
        except HerdrError:
            pass
        try:
            self._app_do("pane.rename", {"pane": pane_id, "name": name})
        except HerdrError as exc:
            if _is_app_window_unavailable(exc):
                target_pane = _strip_machine_prefix(pane_id, self.machine)
                try:
                    def _rename(doc: dict[str, Any]) -> bool:
                        for sp in doc.get("spaces") or []:
                            if not isinstance(sp, dict):
                                continue
                            for tb in sp.get("tabs") or []:
                                if isinstance(tb, dict) and _rename_doc_node(tb.get("root"), target_pane, name):
                                    return True
                        return False

                    self._hc_doc_mutate(_rename)
                except HerdrError:
                    pass

        argv = [kind, *(args or [])]
        cmd_str = with_user_local_path(shlex.join(argv))
        subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0)
        retry_on_transient(
            lambda: self._hc(["send", "--json", term_id, cmd_str], timeout=subprocess_timeout),
            retries=busy_retries,
            delay_s=busy_delay_s,
            is_transient=_is_app_transient_error,
            exhaustion_msg=f"hc agent start {name} exhausted retries",
        )
        expected_model = (
            _extract_model_from_agy_args(args)
            if str(kind or "").strip().lower() == "agy"
            else None
        )
        require_model = bool(expected_model)
        self._wait_for_agent_ready(
            name,
            term_id,
            timeout_ms,
            agent_kind=kind,
            require_model=require_model,
            expected_model=expected_model,
        )
        return {
            "type": "agent_started",
            "agent": {
                "name": name,
                "pane_id": pane_id,
                "terminal_id": term_id,
                "agent": kind,
            },
            "argv": argv,
        }

    def agent_prompt(
        self,
        target: str,
        text: str,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        term_id = self._resolve_terminal(target)
        cmd = ["send"]
        if wait:
            cmd.append("--wait")
        if timeout_ms is not None:
            cmd.extend(["--timeout", str(max(1, math.ceil(timeout_ms / 1000.0)))])
        cmd.extend(["--json", term_id, text])
        if wait:
            subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0) if timeout_ms is not None else None
        else:
            subprocess_timeout = 30.0
        return unwrap_result(self._hc(cmd, timeout=subprocess_timeout))

    def agent_read(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> str:
        term_id = self._resolve_terminal(target)
        output = self._hc(["read", "--lines", str(lines), term_id], parse_json=False)
        return output if isinstance(output, str) else str(output)

    def _notifications_file(self) -> Path:
        return self._metadata_file().with_name("notifications.json")

    def _is_herdr_app_notification_bridge_active(self) -> bool:
        mod_main = self._metadata_file().parent.parent / "mods" / "spaces-plus" / "main.js"
        if not mod_main.is_file():
            return False
        return _probe_herdr_app(self.app_binary) or _probe_hc(self.hc_binary)

    def _enqueue_app_notification(
        self,
        *,
        title: str,
        body: str | None,
        sound: str | None,
        level: str,
        space_name: str | None = "factory-hq",
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        notif_path = self._notifications_file()
        notif_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = notif_path.with_name("notifications.lock")
        now_ms = int(time.time() * 1000)
        entry_id = uuid.uuid4().hex
        entry: dict[str, Any] = {
            "id": entry_id,
            "ts_ms": now_ms,
            "title": title,
            "body": body or "",
            "sound": sound,
            "level": level,
            "space_name": space_name,
        }
        if pane_id:
            entry["pane_id"] = pane_id
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                entries: list[dict[str, Any]] = []
                if notif_path.is_file():
                    try:
                        loaded = json.loads(notif_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("notifications"), list):
                            for item in loaded["notifications"]:
                                if not isinstance(item, dict):
                                    continue
                                ts_ms = item.get("ts_ms")
                                if isinstance(ts_ms, (int, float)) and (now_ms - ts_ms) <= 300_000:
                                    entries.append(item)
                    except (OSError, ValueError):
                        entries = []
                entries.append(entry)
                entries = entries[-20:]
                payload = {"version": 1, "notifications": entries}
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(notif_path.parent),
                    prefix=f".{notif_path.name}.",
                    suffix=".tmp",
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                        json.dump(payload, tmp_file, indent=2, sort_keys=True)
                        tmp_file.write("\n")
                    os.replace(tmp_name, notif_path)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return {"queued": True, "id": entry_id, "path": str(notif_path)}

    @staticmethod
    def _play_host_sound(sound: str) -> dict[str, Any]:
        norm = sound.strip().lower()
        sound_files = {
            "permission": "/usr/share/sounds/freedesktop/stereo/bell.oga",
            "request": "/usr/share/sounds/freedesktop/stereo/dialog-warning.oga",
            "blocked": "/usr/share/sounds/freedesktop/stereo/dialog-warning.oga",
            "done": "/usr/share/sounds/freedesktop/stereo/complete.oga",
        }
        event_names = {
            "permission": "bell",
            "request": "dialog-warning",
            "blocked": "dialog-warning",
            "done": "complete",
        }
        audio_path = sound_files.get(norm)
        if audio_path is None and Path(sound).is_file():
            audio_path = sound

        last_reason = "no_audio_player"
        if audio_path and Path(audio_path).is_file():
            for player in ("paplay", "pw-play"):
                if shutil.which(player):
                    try:
                        proc = subprocess.run(
                            [player, audio_path],
                            timeout=5.0,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if proc.returncode == 0:
                            return {"played": True, "backend": player}
                        last_reason = (proc.stderr or proc.stdout or "").strip() or f"{player} exit {proc.returncode}"
                    except (OSError, subprocess.SubprocessError) as exc:
                        last_reason = str(exc)

        if shutil.which("canberra-gtk-play"):
            event_id = event_names.get(norm, norm)
            try:
                proc = subprocess.run(
                    ["canberra-gtk-play", "-i", event_id],
                    timeout=5.0,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return {"played": True, "backend": "canberra-gtk-play"}
                last_reason = (proc.stderr or proc.stdout or "").strip() or f"canberra-gtk-play exit {proc.returncode}"
            except (OSError, subprocess.SubprocessError) as exc:
                last_reason = str(exc)

        return {"played": False, "reason": last_reason}

    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
        *,
        space_name: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        raw_sound = (sound or "").strip()
        norm_sound: str | None = None if raw_sound.lower() in ("", "none", "off") else raw_sound
        lower_sound = (norm_sound or "").lower()
        if lower_sound == "permission":
            level = "permission"
        elif lower_sound in ("request", "blocked"):
            level = "error"
        elif lower_sound == "done":
            level = "success"
        else:
            level = "info"

        if self._is_herdr_app_notification_bridge_active():
            try:
                app_channel = self._enqueue_app_notification(
                    title=title,
                    body=body,
                    sound=norm_sound,
                    level=level,
                    space_name=space_name or "factory-hq",
                    pane_id=pane_id,
                )
            except OSError as exc:
                app_channel = {"queued": False, "reason": str(exc)}
        else:
            app_channel = {"queued": False, "reason": "bridge_inactive"}

        if shutil.which("notify-send"):
            cmd = ["notify-send", "--app-name=Factory"]
            if lower_sound == "permission":
                cmd.extend(["-u", "critical", "-i", "dialog-password"])
            elif lower_sound in ("request", "blocked"):
                cmd.extend(["-u", "critical"])
            cmd.extend([title, body or ""])
            try:
                proc = subprocess.run(
                    cmd,
                    timeout=5.0,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    desktop_channel: dict[str, Any] = {"shown": True}
                else:
                    err = (proc.stderr or proc.stdout or "").strip() or f"notify-send exit {proc.returncode}"
                    desktop_channel = {"shown": False, "reason": err}
            except (OSError, subprocess.SubprocessError) as exc:
                desktop_channel = {"shown": False, "reason": str(exc)}
        else:
            desktop_channel = {"shown": False, "reason": "notify-send missing"}

        if norm_sound is None:
            sound_channel: dict[str, Any] = {"played": False, "requested": False}
        elif app_channel.get("queued"):
            sound_channel = {"played": True, "requested": True, "backend": "herdr-app"}
        else:
            sound_channel = {"requested": True, **self._play_host_sound(norm_sound)}

        shown = bool(app_channel.get("queued") or desktop_channel.get("shown"))
        sound_played = bool(sound_channel.get("played"))
        result: dict[str, Any] = {
            "shown": shown,
            "sound_played": sound_played,
            "channels": {
                "herdr_app": app_channel,
                "desktop": desktop_channel,
                "sound": sound_channel,
            },
        }
        if not shown:
            result["reason"] = str(desktop_channel.get("reason") or app_channel.get("reason") or "unsupported")
        return result

    def subscribe_events(
        self,
        pane_ids: list[str] | Callable[[], list[str]],
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> bool:
        """Stream `hc events`; a callable pane_ids is re-resolved every SUBSCRIBE_TARGET_REFRESH_S seconds without restarting the stream."""
        dynamic = callable(pane_ids)

        def _resolve_targets() -> set[str]:
            ids = pane_ids() if dynamic else pane_ids
            pane_to_term: dict[str, str] = {}
            for pane in self._flatten_panes():
                term_id = pane.get("terminal_id")
                if not isinstance(term_id, str) or not term_id:
                    continue
                for key in (pane.get("pane_id"), pane.get("name"), term_id):
                    if isinstance(key, str) and key:
                        pane_to_term[key] = term_id
            return {pane_to_term.get(pid, pid) for pid in ids if pid}

        target_terminals = _resolve_targets()
        last_refresh = time.monotonic()
        cmd = [self.hc_binary, "events", "--json"]
        if not dynamic and len(target_terminals) == 1:
            cmd.extend(["--terminal", next(iter(target_terminals))])

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError:
            return False

        try:
            stdout = proc.stdout
            if stdout is None:
                return False
            fd = stdout.fileno()
            buffer = bytearray()
            while not stop_event.is_set():
                if dynamic and time.monotonic() - last_refresh >= SUBSCRIBE_TARGET_REFRESH_S:
                    last_refresh = time.monotonic()
                    try:
                        target_terminals = _resolve_targets()
                    except HerdrError:
                        pass
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    if proc.poll() is not None:
                        return stop_event.is_set()
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    return stop_event.is_set()
                buffer.extend(chunk)
                while b"\n" in buffer and not stop_event.is_set():
                    raw_line, _, rest = buffer.partition(b"\n")
                    buffer = bytearray(rest)
                    stripped = raw_line.decode("utf-8", errors="replace").strip()
                    if not stripped:
                        continue
                    try:
                        event = json.loads(stripped)
                    except ValueError:
                        return False
                    if not isinstance(event, dict):
                        return False
                    if isinstance(event.get("terminals"), list) and "type" not in event and "kind" not in event:
                        continue
                    if dynamic or len(target_terminals) > 1:
                        raw_term = event.get("terminal")
                        if isinstance(raw_term, dict):
                            ev_term = raw_term.get("address") or event.get("address") or event.get("terminal_id")
                        else:
                            ev_term = raw_term or event.get("address") or event.get("terminal_id")
                        if isinstance(ev_term, str) and ev_term and ev_term not in target_terminals:
                            continue
                    on_event(event)
            return True
        except (OSError, ValueError):
            return False
        finally:
            try:
                proc.terminate()
            except OSError:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.SubprocessError:
                try:
                    proc.kill()
                except OSError:
                    pass
