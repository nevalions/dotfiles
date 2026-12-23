"""Scoped OpenSSH ControlMaster multiplexing helpers for Factory sweeps."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Mapping

DEFAULT_SSH_MUX_PERSIST_S = 30
DEFAULT_SSH_CONNECT_TIMEOUT_S = 15
DEFAULT_GIT_FETCH_TIMEOUT_S = 45.0
DEFAULT_GIT_RETRY_ATTEMPTS = 2
DEFAULT_GIT_RETRY_BACKOFF_S = 3.0

_FALSEY_ENV = frozenset({"0", "false", "no", "off"})
_NETWORK_SCHEMES = frozenset({"ssh", "git+ssh", "http", "https", "git"})
_SSH_SCHEMES = frozenset({"ssh", "git+ssh"})
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://")
_SCP_SSH_RE = re.compile(r"^(?:[^@/\s]+@)?(?:\[[^\]]+\]|[^:/\s]+):.+")
_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_TRANSIENT_GIT_TRANSPORT_RE = re.compile(
    r"(?:"
    r"timed out"
    r"|connection reset by peer"
    r"|kex_exchange_identification"
    r"|could not read from remote repository"
    r"|broken pipe"
    r"|early eof"
    r")",
    re.IGNORECASE,
)
_PERMANENT_GIT_TRANSPORT_RE = re.compile(
    r"(?:"
    r"does not appear to be a git repository"
    r"|repository not found"
    r"|permission denied"
    r"|authentication failed"
    r"|host key verification failed"
    r"|could not read username"
    r"|terminal prompts disabled"
    r")",
    re.IGNORECASE,
)


def is_transient_git_transport_error(output: str | BaseException | None) -> bool:
    """Return True when git transport failed due to a transient SSH/network/timeout error."""
    if isinstance(output, subprocess.TimeoutExpired):
        return True
    text = str(output or "")
    if not text:
        return False
    if _PERMANENT_GIT_TRANSPORT_RE.search(text):
        return False
    return bool(_TRANSIENT_GIT_TRANSPORT_RE.search(text))


def _timeout_to_completed(exc: subprocess.TimeoutExpired) -> subprocess.CompletedProcess[str]:
    out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
    err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
    note = f"timed out after {exc.timeout}s" if exc.timeout is not None else "timed out"
    stderr = f"{err.strip()}\n{note}".strip() if err.strip() else note
    return subprocess.CompletedProcess(exc.cmd, 124, stdout=out, stderr=stderr)


def run_git_with_transient_retry(
    run_fn: Callable[[], subprocess.CompletedProcess[str]],
    *,
    attempts: int = DEFAULT_GIT_RETRY_ATTEMPTS,
    backoff_s: float = DEFAULT_GIT_RETRY_BACKOFF_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    """Run a git command callable with bounded retries on transient transport/timeout errors."""
    max_attempts = max(1, int(attempts))
    delay = max(0.0, float(backoff_s))
    last_proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            proc = run_fn()
        except subprocess.TimeoutExpired as exc:
            last_proc = _timeout_to_completed(exc)
            if attempt < max_attempts:
                if delay > 0:
                    sleep_fn(delay)
                continue
            return last_proc
        if proc.returncode == 0:
            return proc
        last_proc = proc
        combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        if attempt < max_attempts and is_transient_git_transport_error(combined):
            if delay > 0:
                sleep_fn(delay)
            continue
        return proc
    assert last_proc is not None
    return last_proc


def ssh_mux_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get("FACTORY_SSH_MUX", "1")).strip().lower()
    return raw not in _FALSEY_ENV


def _remote_scheme(url: str) -> str | None:
    match = _SCHEME_RE.match(url.strip())
    if not match:
        return None
    return match.group(1).lower()


def is_ssh_remote_url(url: str) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    scheme = _remote_scheme(text)
    if scheme is not None:
        return scheme in _SSH_SCHEMES
    if _WIN_DRIVE_RE.match(text):
        return False
    if text.startswith(("/", "./", "../", "~")):
        return False
    return bool(_SCP_SSH_RE.match(text))


def is_network_remote_url(url: str) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    scheme = _remote_scheme(text)
    if scheme is not None:
        return scheme in _NETWORK_SCHEMES
    if _WIN_DRIVE_RE.match(text):
        return False
    if text.startswith(("/", "./", "../", "~")):
        return False
    return bool(_SCP_SSH_RE.match(text))


def build_git_ssh_command(
    control_path_template: str,
    *,
    persist_s: int = DEFAULT_SSH_MUX_PERSIST_S,
    connect_timeout_s: int = DEFAULT_SSH_CONNECT_TIMEOUT_S,
    ssh_bin: str = "ssh",
) -> str:
    persist = max(0, int(persist_s))
    timeout = max(1, int(connect_timeout_s))
    parts = [
        ssh_bin,
        "-o",
        "BatchMode=yes",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={control_path_template}",
        "-o",
        f"ControlPersist={persist}s",
        "-o",
        "ConnectionAttempts=1",
        "-o",
        f"ConnectTimeout={timeout}",
    ]
    return " ".join(shlex.quote(part) for part in parts)


def _pick_socket_parent_dir() -> str | None:
    tmp_path = Path("/tmp")
    if tmp_path.is_dir() and os.access(tmp_path, os.W_OK | os.X_OK):
        return str(tmp_path)
    return None


def _close_control_sockets(
    socket_dir: str,
    *,
    ssh_bin: str = "ssh",
    exit_timeout_s: float = 2.0,
) -> None:
    try:
        entries = sorted(os.scandir(socket_dir), key=lambda item: item.name)
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISSOCK(st.st_mode):
            continue
        try:
            subprocess.run(
                [
                    ssh_bin,
                    "-O",
                    "exit",
                    "-o",
                    f"ControlPath={entry.path}",
                    "dummy",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=exit_timeout_s,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


class ScopedSshMux:
    """Context manager providing a short-lived GIT_SSH_COMMAND ControlMaster."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        persist_s: int = DEFAULT_SSH_MUX_PERSIST_S,
        connect_timeout_s: int = DEFAULT_SSH_CONNECT_TIMEOUT_S,
        ssh_bin: str = "ssh",
        respect_existing_git_ssh_command: bool = True,
        env: Mapping[str, str] | None = None,
        socket_parent_dir: str | None = None,
        exit_timeout_s: float = 2.0,
    ) -> None:
        self._enabled_override = enabled
        self.persist_s = max(0, int(persist_s))
        self.connect_timeout_s = max(1, int(connect_timeout_s))
        self.ssh_bin = ssh_bin
        self.respect_existing_git_ssh_command = respect_existing_git_ssh_command
        self._env = os.environ if env is None else env
        self._socket_parent_dir = socket_parent_dir
        self._exit_timeout_s = exit_timeout_s
        self.active = False
        self.socket_dir: str | None = None
        self.git_ssh_command: str | None = None

    def env_overlay(self) -> dict[str, str]:
        if not self.active or not self.git_ssh_command:
            return {}
        return {"GIT_SSH_COMMAND": self.git_ssh_command}

    def __enter__(self) -> ScopedSshMux:
        want_enabled = (
            ssh_mux_enabled(self._env)
            if self._enabled_override is None
            else bool(self._enabled_override)
        )
        existing = str(self._env.get("GIT_SSH_COMMAND", "")).strip()
        if not want_enabled or (self.respect_existing_git_ssh_command and existing):
            self.active = False
            self.socket_dir = None
            self.git_ssh_command = None
            return self

        parent_dir = self._socket_parent_dir or _pick_socket_parent_dir()
        socket_dir = tempfile.mkdtemp(prefix="fmux-", dir=parent_dir)
        os.chmod(socket_dir, 0o700)
        control_path = os.path.join(socket_dir, "%C")
        self.socket_dir = socket_dir
        self.git_ssh_command = build_git_ssh_command(
            control_path,
            persist_s=self.persist_s,
            connect_timeout_s=self.connect_timeout_s,
            ssh_bin=self.ssh_bin,
        )
        self.active = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        socket_dir = self.socket_dir
        self.active = False
        self.socket_dir = None
        self.git_ssh_command = None
        if not socket_dir:
            return
        try:
            _close_control_sockets(
                socket_dir,
                ssh_bin=self.ssh_bin,
                exit_timeout_s=self._exit_timeout_s,
            )
        finally:
            shutil.rmtree(socket_dir, ignore_errors=True)
