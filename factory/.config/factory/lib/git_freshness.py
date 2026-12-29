"""Git freshness probing, safe fast-forward auto-pull, origin/<default> base resolution, and ephemeral read worktrees."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from .beads import iter_code_repo_candidates
from .ssh_mux import ScopedSshMux, is_network_remote_url

DEFAULT_FRESHNESS_MAX_WORKERS = 1
DEFAULT_FRESHNESS_PACE_S = 0.5
DEFAULT_FRESHNESS_PACE_UNMUXED_S = 1.5


def _resolve_freshness_max_workers(max_workers: int | None) -> int:
    if max_workers is not None:
        return max(1, int(max_workers))
    raw = os.environ.get("FACTORY_GIT_FRESHNESS_MAX_WORKERS", "").strip()
    if not raw:
        return DEFAULT_FRESHNESS_MAX_WORKERS
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_FRESHNESS_MAX_WORKERS
    return max(1, min(parsed, 4))


def _resolve_freshness_pace_s(pace_s: float | None, *, mux_active: bool) -> float:
    if pace_s is not None:
        return max(0.0, float(pace_s))
    raw = os.environ.get("FACTORY_GIT_FRESHNESS_PACE_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_FRESHNESS_PACE_S if mux_active else DEFAULT_FRESHNESS_PACE_UNMUXED_S


def _git_env(
    *,
    non_interactive: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    if non_interactive:
        env["GIT_TERMINAL_PROMPT"] = "0"
    if extra_env:
        env.update(extra_env)
    return env


def _run_git(
    repo_path: Path,
    *args: str,
    timeout: float = 10.0,
    non_interactive: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(non_interactive=non_interactive, extra_env=extra_env),
        timeout=timeout,
    )


def _is_git_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        proc = _run_git(path, "rev-parse", "--is-inside-work-tree", timeout=5.0)
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def _is_linked_worktree(path: Path) -> bool:
    """Return True when path is a linked git worktree (.git file pointing to a worktree gitdir with commondir)."""
    try:
        dot_git = path / ".git"
        if not dot_git.is_file():
            return False
        first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
        if not first_line or not first_line[0].startswith("gitdir:"):
            return False
        raw_gitdir = first_line[0].split(":", 1)[1].strip()
        if not raw_gitdir:
            return False
        gitdir = Path(raw_gitdir)
        if not gitdir.is_absolute():
            gitdir = (path / gitdir).resolve()
        return (gitdir / "commondir").is_file()
    except OSError:
        return False


_REPO_GIT_LOCK_STATE = threading.local()


def _resolve_git_lock_dir() -> Path:
    candidates: list[Path] = []
    override = os.environ.get("FACTORY_GIT_LOCK_DIR", "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        candidates.append(Path(xdg_state).expanduser() / "factory" / "locks")
    else:
        candidates.append(Path.home() / ".local" / "state" / "factory" / "locks")
    candidates.append(Path(tempfile.gettempdir()) / f"factory-git-locks-{os.getuid()}")
    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            if os.access(cand, os.W_OK | os.X_OK):
                return cand
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def _git_common_dir(repo_path: Path) -> Path:
    try:
        proc = _run_git(repo_path, "rev-parse", "--git-common-dir", timeout=5.0)
        if proc.returncode == 0 and proc.stdout.strip():
            raw = Path(proc.stdout.strip())
            resolved = raw if raw.is_absolute() else (repo_path / raw)
            return resolved.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        dot_git = repo_path / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        return repo_path.resolve()
    except OSError:
        return repo_path


def _repo_git_lock_path(repo_path: Path) -> Path:
    key = str(_git_common_dir(repo_path))
    digest = hashlib.sha1(key.encode("utf-8", errors="replace")).hexdigest()[:16]
    return _resolve_git_lock_dir() / f"git-repo-{digest}.lock"


@contextlib.contextmanager
def repo_git_lock(
    repo_path: Path,
    *,
    blocking: bool = False,
    timeout_s: float = 0.0,
) -> Iterator[bool]:
    """Acquire a cross-process, thread-reentrant advisory flock for mutating git operations on a repo."""
    lock_path = _repo_git_lock_path(repo_path)
    depths: dict[str, int] | None = getattr(_REPO_GIT_LOCK_STATE, "depths", None)
    if depths is None:
        depths = {}
        _REPO_GIT_LOCK_STATE.depths = depths
    lock_key = str(lock_path)
    if depths.get(lock_key, 0) > 0:
        depths[lock_key] += 1
        try:
            yield True
        finally:
            depths[lock_key] -= 1
            if depths[lock_key] <= 0:
                depths.pop(lock_key, None)
        return

    fd: int | None = None
    acquired = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        if not blocking:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        elif timeout_s <= 0:
            fcntl.flock(fd, fcntl.LOCK_EX)
            acquired = True
        else:
            deadline = time.monotonic() + float(timeout_s)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        acquired = False
                        break
                    time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))
    except OSError:
        acquired = True
    if not acquired:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        yield False
        return

    depths[lock_key] = 1
    try:
        yield True
    finally:
        depths[lock_key] -= 1
        if depths[lock_key] <= 0:
            depths.pop(lock_key, None)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _git_rev_parse(repo_path: Path, ref: str) -> str:
    try:
        proc = _run_git(repo_path, "rev-parse", "--verify", "--quiet", ref, timeout=5.0)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_remote_url(repo_path: Path, remote: str) -> str:
    try:
        proc = _run_git(repo_path, "remote", "get-url", remote, timeout=5.0)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_current_branch(repo_path: Path) -> str:
    try:
        proc = _run_git(repo_path, "branch", "--show-current", timeout=5.0)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_is_dirty(repo_path: Path) -> bool:
    try:
        proc = _run_git(repo_path, "status", "--porcelain", "--untracked-files=normal", timeout=5.0)
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _git_dir(repo_path: Path) -> Path | None:
    try:
        proc = _run_git(repo_path, "rev-parse", "--git-dir", timeout=5.0)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        raw_dir = Path(proc.stdout.strip())
        return raw_dir if raw_dir.is_absolute() else (repo_path / raw_dir)
    except (OSError, subprocess.SubprocessError):
        return None


def _git_has_unmerged_entries(repo_path: Path) -> bool | None:
    try:
        proc = _run_git(repo_path, "ls-files", "-u", timeout=5.0)
        if proc.returncode != 0:
            return None
        return bool(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None


def _is_orphaned_rebase_head(repo_path: Path, git_dir: Path) -> bool:
    rebase_head = git_dir / "REBASE_HEAD"
    try:
        if not os.path.lexists(rebase_head):
            return False
        st = os.lstat(rebase_head)
        if not stat.S_ISREG(st.st_mode):
            return False
    except OSError:
        return False
    active_markers = (
        "MERGE_HEAD",
        "rebase-merge",
        "rebase-apply",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_LOG",
    )
    for name in active_markers:
        if os.path.lexists(git_dir / name):
            return False
    if not _git_current_branch(repo_path):
        return False
    unmerged = _git_has_unmerged_entries(repo_path)
    return unmerged is False


def _git_in_progress_op(repo_path: Path) -> str:
    """Return active git state-machine op name if merge/rebase/cherry-pick/revert/bisect is in progress."""
    git_dir = _git_dir(repo_path)
    if git_dir is None:
        return ""
    markers: tuple[tuple[str, str], ...] = (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("BISECT_LOG", "bisect"),
    )
    for name, label in markers:
        if os.path.lexists(git_dir / name):
            return label
    if os.path.lexists(git_dir / "REBASE_HEAD"):
        if _is_orphaned_rebase_head(repo_path, git_dir):
            return ""
        return "rebase"
    return ""


def _git_has_staged_changes(repo_path: Path) -> bool:
    """Return True when the git index has staged changes relative to HEAD."""
    try:
        proc = _run_git(repo_path, "diff", "--cached", "--quiet", timeout=5.0)
        if proc.returncode == 0:
            return False
        if proc.returncode == 1:
            return True
        return True
    except (OSError, subprocess.SubprocessError):
        return True


def _git_ahead_behind(repo_path: Path, local_sha: str, remote_sha: str) -> tuple[int | None, int | None]:
    if not local_sha or not remote_sha:
        return (None, None)
    if local_sha == remote_sha:
        return (0, 0)
    try:
        proc = _run_git(
            repo_path,
            "rev-list",
            "--left-right",
            "--count",
            f"{local_sha}...{remote_sha}",
            timeout=5.0,
        )
        if proc.returncode != 0:
            return (None, None)
        parts = proc.stdout.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return (int(parts[0]), int(parts[1]))
    except (OSError, subprocess.SubprocessError):
        pass
    return (None, None)


def _remote_tracks_branches(repo_path: Path, remote: str) -> bool:
    """Return False when remote.<remote>.fetch is configured without mapping into refs/remotes/<remote>/."""
    try:
        proc = _run_git(repo_path, "config", "--get-all", f"remote.{remote}.fetch", timeout=5.0)
    except (OSError, subprocess.SubprocessError):
        return True
    if proc.returncode != 0:
        return True
    refspecs = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not refspecs:
        return True
    target_prefix = f"refs/remotes/{remote}/"
    for spec in refspecs:
        if ":" not in spec:
            continue
        _src, dst = spec.split(":", 1)
        if target_prefix in dst:
            return True
    return False


def _detect_default_branch(repo_path: Path, *, remote: str = "origin", current_branch: str = "") -> str:
    try:
        proc = _run_git(
            repo_path,
            "symbolic-ref",
            "--quiet",
            "--short",
            f"refs/remotes/{remote}/HEAD",
            timeout=5.0,
        )
        if proc.returncode == 0:
            sym = proc.stdout.strip()
            prefix = f"{remote}/"
            if sym.startswith(prefix) and len(sym) > len(prefix):
                return sym[len(prefix):]
    except (OSError, subprocess.SubprocessError):
        pass
    for cand in ("main", "master"):
        if _git_rev_parse(repo_path, f"refs/heads/{cand}"):
            return cand
    for cand in ("main", "master"):
        if _git_rev_parse(repo_path, f"refs/remotes/{remote}/{cand}"):
            return cand
    if current_branch:
        return current_branch
    return "main"


def _fetch_origin_branch(
    repo_path: Path,
    default_branch: str,
    *,
    remote: str = "origin",
    fetch_timeout: float = 15.0,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    try:
        proc = _run_git(
            repo_path,
            "fetch",
            "--quiet",
            remote,
            default_branch,
            timeout=fetch_timeout,
            non_interactive=True,
            extra_env=extra_env,
        )
    except subprocess.TimeoutExpired:
        return (False, f"fetch timed out after {fetch_timeout:.0f}s")
    except OSError as exc:
        return (False, f"{type(exc).__name__}: {exc}")
    if proc.returncode == 0:
        return (True, "")
    err = (proc.stderr or proc.stdout or f"git fetch exited {proc.returncode}").strip()
    return (False, err.splitlines()[0][:240] if err else f"git fetch exited {proc.returncode}")


@dataclass(frozen=True)
class RepoFreshness:
    """Read-only freshness status for a local primary git checkout."""

    repo_name: str
    repo_path: str
    default_branch: str
    current_branch: str
    remote: str
    remote_url: str
    head_sha: str
    local_default_sha: str
    remote_sha: str
    behind_count: int | None
    ahead_count: int | None
    dirty: bool
    fetch_attempted: bool
    fetch_ok: bool | None
    fetch_error: str
    status: str
    checked_at: float

    @property
    def is_behind(self) -> bool:
        return self.behind_count is not None and self.behind_count > 0

    @property
    def is_diverged(self) -> bool:
        return (
            self.behind_count is not None
            and self.behind_count > 0
            and self.ahead_count is not None
            and self.ahead_count > 0
        )

    @property
    def is_offline(self) -> bool:
        return self.status == "offline"

    @property
    def needs_attention(self) -> bool:
        return self.is_behind or self.is_offline or self.status == "error"

    def summary_label(self) -> str:
        parts: list[str] = []
        if self.status == "offline":
            if self.is_behind:
                parts.append(f"offline(behind {self.behind_count})")
            else:
                parts.append("offline")
        elif self.status == "no_remote":
            parts.append("no-remote")
        elif self.status == "pinned":
            parts.append("pinned")
        elif self.status == "error":
            parts.append("error")
        elif self.is_behind:
            parts.append(f"behind {self.behind_count}")
            if self.ahead_count:
                parts.append(f"ahead {self.ahead_count}")
        elif self.ahead_count:
            parts.append(f"ahead {self.ahead_count}")
        else:
            parts.append("fresh")
        if self.dirty:
            parts.append("dirty")
        return ", ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SpawnBaseResolution:
    """Result of resolving a worktree base ref from origin/<default> with explicit fallback details."""

    base_ref: str
    base_sha: str
    default_branch: str
    remote: str
    source: str
    fetch_attempted: bool
    fetch_ok: bool | None
    fetch_error: str
    fallback_used: bool
    primary_branch: str
    primary_behind_count: int | None
    primary_ahead_count: int | None
    primary_dirty: bool
    warning: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def probe_repo_freshness(
    repo_path: str | Path,
    *,
    default_branch: str | None = None,
    remote: str = "origin",
    fetch: bool = False,
    fetch_timeout: float = 15.0,
    repo_name: str = "",
    extra_env: Mapping[str, str] | None = None,
) -> RepoFreshness:
    """Inspect a primary git checkout without modifying its working tree or local branches."""
    raw = Path(repo_path).expanduser()
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = raw
    name = repo_name.strip() or resolved.name or str(resolved)
    checked_at = time.time()

    if not _is_git_repo(resolved):
        return RepoFreshness(
            repo_name=name,
            repo_path=str(resolved),
            default_branch=default_branch or "",
            current_branch="",
            remote=remote,
            remote_url="",
            head_sha="",
            local_default_sha="",
            remote_sha="",
            behind_count=None,
            ahead_count=None,
            dirty=False,
            fetch_attempted=False,
            fetch_ok=None,
            fetch_error="not_a_git_repo",
            status="error",
            checked_at=checked_at,
        )

    current_branch = _git_current_branch(resolved)
    eff_branch = (default_branch or "").strip() or _detect_default_branch(
        resolved,
        remote=remote,
        current_branch=current_branch,
    )
    remote_url = _git_remote_url(resolved, remote)
    dirty = _git_is_dirty(resolved)
    head_sha = _git_rev_parse(resolved, "HEAD")
    local_default_sha = _git_rev_parse(resolved, f"refs/heads/{eff_branch}")

    existing_remote_sha = _git_rev_parse(resolved, f"refs/remotes/{remote}/{eff_branch}") if remote_url else ""
    is_tag_pinned = bool(
        remote_url
        and not existing_remote_sha
        and not _remote_tracks_branches(resolved, remote)
    )

    fetch_attempted = False
    fetch_ok: bool | None = None
    fetch_error = ""
    if fetch and remote_url and not is_tag_pinned:
        fetch_attempted = True
        fetch_ok, fetch_error = _fetch_origin_branch(
            resolved,
            eff_branch,
            remote=remote,
            fetch_timeout=fetch_timeout,
            extra_env=extra_env,
        )

    remote_sha = (
        existing_remote_sha
        if is_tag_pinned
        else (_git_rev_parse(resolved, f"refs/remotes/{remote}/{eff_branch}") if remote_url else "")
    )
    compare_local_sha = local_default_sha or head_sha
    ahead_count, behind_count = _git_ahead_behind(resolved, compare_local_sha, remote_sha)

    if not remote_url:
        status = "no_remote"
    elif is_tag_pinned:
        status = "pinned"
    elif fetch_attempted and fetch_ok is False:
        status = "offline"
    elif fetch_attempted and fetch_ok is True and not remote_sha:
        status = "error"
        if not fetch_error:
            fetch_error = f"missing_ref:{remote}/{eff_branch}"
    elif behind_count is not None and behind_count > 0:
        status = "behind"
    else:
        status = "fresh"

    return RepoFreshness(
        repo_name=name,
        repo_path=str(resolved),
        default_branch=eff_branch,
        current_branch=current_branch,
        remote=remote,
        remote_url=remote_url,
        head_sha=head_sha,
        local_default_sha=local_default_sha,
        remote_sha=remote_sha,
        behind_count=behind_count,
        ahead_count=ahead_count,
        dirty=dirty,
        fetch_attempted=fetch_attempted,
        fetch_ok=fetch_ok,
        fetch_error=fetch_error,
        status=status,
        checked_at=checked_at,
    )


def resolve_origin_base(
    repo_root: str | Path,
    default_branch: str,
    *,
    remote: str = "origin",
    fetch_timeout: float = 20.0,
) -> SpawnBaseResolution:
    """Fetch remote/<default_branch> and return base ref/SHA with explicit fallback metadata."""
    resolved = Path(repo_root).expanduser().resolve()
    eff_branch = (default_branch or "").strip() or _detect_default_branch(resolved, remote=remote)
    primary_branch = _git_current_branch(resolved)
    primary_dirty = _git_is_dirty(resolved)
    head_sha = _git_rev_parse(resolved, "HEAD")
    local_default_sha = _git_rev_parse(resolved, f"refs/heads/{eff_branch}")
    remote_url = _git_remote_url(resolved, remote)

    fetch_attempted = False
    fetch_ok: bool | None = None
    fetch_error = ""

    if remote_url:
        fetch_attempted = True
        fetch_ok, fetch_error = _fetch_origin_branch(
            resolved,
            eff_branch,
            remote=remote,
            fetch_timeout=fetch_timeout,
        )
        remote_sha = _git_rev_parse(resolved, f"refs/remotes/{remote}/{eff_branch}")
        compare_local_sha = local_default_sha or head_sha
        ahead_count, behind_count = _git_ahead_behind(resolved, compare_local_sha, remote_sha)
        if fetch_ok and remote_sha:
            return SpawnBaseResolution(
                base_ref=f"{remote}/{eff_branch}",
                base_sha=remote_sha,
                default_branch=eff_branch,
                remote=remote,
                source="origin_fresh",
                fetch_attempted=True,
                fetch_ok=True,
                fetch_error="",
                fallback_used=False,
                primary_branch=primary_branch,
                primary_behind_count=behind_count,
                primary_ahead_count=ahead_count,
                primary_dirty=primary_dirty,
                warning="",
            )
        if fetch_ok and not fetch_error:
            fetch_ok = False
            fetch_error = f"missing_ref:{remote}/{eff_branch}"
    else:
        ahead_count, behind_count = (None, None)

    if local_default_sha:
        base_ref = eff_branch
        base_sha = local_default_sha
        source = "local_default"
    else:
        base_ref = "HEAD"
        base_sha = head_sha
        source = "local_head"

    notes: list[str] = []
    if behind_count is not None and behind_count > 0:
        notes.append(f"primary behind {behind_count}")
    if primary_dirty:
        notes.append("primary dirty")
    suffix = f" [{', '.join(notes)}]" if notes else ""
    if fetch_attempted:
        warning = (
            f"Failed to fetch {remote}/{eff_branch} ({fetch_error}); "
            f"falling back to {source} ({base_ref} @ {base_sha[:8]}){suffix}"
        )
    else:
        warning = (
            f"No remote '{remote}' configured; "
            f"using {source} ({base_ref} @ {base_sha[:8]}){suffix}"
        )

    return SpawnBaseResolution(
        base_ref=base_ref,
        base_sha=base_sha,
        default_branch=eff_branch,
        remote=remote,
        source=source,
        fetch_attempted=fetch_attempted,
        fetch_ok=fetch_ok,
        fetch_error=fetch_error,
        fallback_used=True,
        primary_branch=primary_branch,
        primary_behind_count=behind_count,
        primary_ahead_count=ahead_count,
        primary_dirty=primary_dirty,
        warning=warning,
    )


@contextlib.contextmanager
def ephemeral_origin_worktree(
    repo_root: str | Path,
    *,
    default_branch: str | None = None,
    remote: str = "origin",
    fetch_timeout: float = 15.0,
    prefix: str = "factory-read-",
) -> Iterator[tuple[Path, SpawnBaseResolution | None]]:
    """Yield a detached read-only worktree at origin/<default>, degrading gracefully when offline or non-git."""
    raw = Path(repo_root).expanduser()
    if not raw.is_dir() or not _is_git_repo(raw):
        yield (raw, None)
        return
    resolved = raw.resolve()
    eff_branch = (default_branch or "").strip() or _detect_default_branch(resolved, remote=remote)
    res = resolve_origin_base(resolved, eff_branch, remote=remote, fetch_timeout=fetch_timeout)
    if res.source != "origin_fresh" or not res.base_sha:
        yield (resolved, res)
        return

    tmp_dir: Path | None = None
    wt_path: Path | None = None
    wt_added = False
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix=prefix))
        wt_path = tmp_dir / "wt"
        proc = _run_git(
            resolved,
            "worktree",
            "add",
            "--detach",
            str(wt_path),
            res.base_sha,
            timeout=20.0,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[0][:200]
            fallback_res = replace(
                res,
                source="primary_fallback",
                fallback_used=True,
                warning=f"Failed to create ephemeral read worktree ({err}); using primary checkout",
            )
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir = None
            wt_path = None
            yield (resolved, fallback_res)
            return
        wt_added = True
        yield (wt_path, res)
    finally:
        if wt_added and wt_path is not None:
            try:
                _run_git(resolved, "worktree", "remove", "--force", str(wt_path), timeout=15.0)
            except (OSError, subprocess.SubprocessError):
                pass
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if wt_added and wt_path is not None and wt_path.exists():
            try:
                _run_git(resolved, "worktree", "prune", timeout=10.0)
            except (OSError, subprocess.SubprocessError):
                pass


def _resolve_repo_hint(entry: str | Path, home: Path, *, wiki_dir: str | Path | None = None) -> Path:
    raw = str(entry or "").strip()
    if "/" in raw or raw.startswith("~") or raw.startswith("."):
        return Path(raw).expanduser()
    if raw in ("dotfiles", "ansible"):
        return home / raw
    if raw == "wiki":
        if wiki_dir is not None:
            return Path(wiki_dir).expanduser()
        return home / "vault" / "linroot-wiki-code"
    return home / "code" / raw


def discover_freshness_repos(
    *,
    home: Path | None = None,
    wiki_dir: str | Path | None = None,
    extra_repos: Sequence[str | Path] = (),
) -> list[tuple[str, Path]]:
    """Discover ~/dotfiles, ~/ansible, ~/code/* git repos, and wiki without mutating any checkout."""
    base_home = (home or Path.home()).expanduser()
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _add(name: str, path: Path) -> None:
        if not path.is_dir():
            return
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            return
        if not _is_git_repo(resolved):
            return
        seen.add(resolved)
        out.append((name, resolved))

    _add("dotfiles", base_home / "dotfiles")
    _add("ansible", base_home / "ansible")

    for child in iter_code_repo_candidates(base_home / "code"):
        if not _is_linked_worktree(child):
            _add(child.name, child)

    resolved_wiki: Path | None = None
    if wiki_dir is not None:
        resolved_wiki = Path(wiki_dir).expanduser()
    elif home is not None:
        resolved_wiki = base_home / "vault" / "linroot-wiki-code"
    else:
        try:
            from .wiki_hub import resolve_wiki_dir

            resolved_wiki = resolve_wiki_dir()
        except Exception:
            resolved_wiki = base_home / "vault" / "linroot-wiki-code"
    if resolved_wiki is not None:
        _add("wiki", resolved_wiki)

    for extra in extra_repos:
        cand = _resolve_repo_hint(extra, base_home)
        _add(cand.name or str(extra), cand)

    return out


def _repo_will_network_fetch(repo_path: Path, *, remote: str = "origin") -> bool:
    remote_url = _git_remote_url(repo_path, remote)
    if not remote_url or not is_network_remote_url(remote_url):
        return False
    current_branch = _git_current_branch(repo_path)
    eff_branch = _detect_default_branch(repo_path, remote=remote, current_branch=current_branch)
    existing_remote_sha = _git_rev_parse(repo_path, f"refs/remotes/{remote}/{eff_branch}")
    if not existing_remote_sha and not _remote_tracks_branches(repo_path, remote):
        return False
    return True


def probe_local_repo_freshness(
    *,
    repos: Sequence[str | Path | tuple[str, Path]] | None = None,
    extra_repos: Sequence[str | Path] = (),
    wiki_dir: str | Path | None = None,
    fetch: bool = False,
    fetch_timeout: float = 15.0,
    home: Path | None = None,
    max_workers: int | None = None,
    pace_s: float | None = None,
    use_ssh_mux: bool | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[RepoFreshness]:
    """Probe freshness for discovered or explicit local repositories."""
    base_home = (home or Path.home()).expanduser()
    targets: list[tuple[str, Path]] = []
    if repos is not None:
        seen: set[Path] = set()
        for entry in repos:
            if isinstance(entry, tuple) and len(entry) == 2:
                name, p_raw = str(entry[0]), Path(entry[1]).expanduser()
            else:
                raw_entry = str(entry or "").strip()
                eff_wiki_dir = wiki_dir
                if raw_entry == "wiki" and eff_wiki_dir is None and home is None:
                    try:
                        from .wiki_hub import resolve_wiki_dir

                        eff_wiki_dir = resolve_wiki_dir()
                    except Exception:
                        eff_wiki_dir = None
                p_raw = _resolve_repo_hint(entry, base_home, wiki_dir=eff_wiki_dir)
                name = "wiki" if raw_entry == "wiki" else (p_raw.name or raw_entry)
            try:
                resolved = p_raw.resolve()
            except OSError:
                resolved = p_raw
            if resolved in seen:
                continue
            seen.add(resolved)
            targets.append((name, resolved))
    else:
        targets = discover_freshness_repos(home=home, wiki_dir=wiki_dir, extra_repos=extra_repos)

    if not targets:
        return []

    if not fetch:
        return [
            probe_repo_freshness(
                path,
                fetch=False,
                fetch_timeout=fetch_timeout,
                repo_name=name,
            )
            for name, path in targets
        ]

    eff_workers = min(_resolve_freshness_max_workers(max_workers), len(targets))
    connect_timeout_s = int(max(5, min(fetch_timeout, 30)))

    with ScopedSshMux(
        enabled=use_ssh_mux,
        connect_timeout_s=connect_timeout_s,
    ) as mux:
        extra_env = mux.env_overlay() or None
        eff_pace_s = _resolve_freshness_pace_s(pace_s, mux_active=mux.active)

        if eff_workers > 1:
            gate_lock = threading.Lock()
            next_slot: list[float | None] = [None]

            def _paced_probe(name: str, path: Path) -> RepoFreshness:
                if eff_pace_s > 0.0:
                    should_pace = not path.exists() or (
                        (path / ".git").exists() and _repo_will_network_fetch(path)
                    )
                    if should_pace:
                        with gate_lock:
                            now = time.monotonic()
                            slot = next_slot[0]
                            if slot is None:
                                next_slot[0] = now + eff_pace_s
                                wait_s = 0.0
                            elif now < slot:
                                wait_s = slot - now
                                next_slot[0] = slot + eff_pace_s
                            else:
                                next_slot[0] = now + eff_pace_s
                                wait_s = 0.0
                        if wait_s > 0.0:
                            sleep_fn(wait_s)
                return probe_repo_freshness(
                    path,
                    fetch=True,
                    fetch_timeout=fetch_timeout,
                    repo_name=name,
                    extra_env=extra_env,
                )

            with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                futs = [pool.submit(_paced_probe, name, path) for name, path in targets]
                return [fut.result() for fut in futs]

        results: list[RepoFreshness] = []
        pending_pace = False
        for name, path in targets:
            if pending_pace and eff_pace_s > 0.0:
                skip_pace = path.exists() and (
                    not (path / ".git").exists() or not _repo_will_network_fetch(path)
                )
                if not skip_pace:
                    sleep_fn(eff_pace_s)
                    pending_pace = False
            res = probe_repo_freshness(
                path,
                fetch=True,
                fetch_timeout=fetch_timeout,
                repo_name=name,
                extra_env=extra_env,
            )
            results.append(res)
            if res.fetch_attempted and is_network_remote_url(res.remote_url):
                pending_pace = True
        return results


@dataclass(frozen=True)
class RepoPullResult:
    """Outcome of attempting a safe automatic fast-forward pull on a primary checkout."""

    repo_name: str
    repo_path: str
    default_branch: str
    current_branch: str
    action: str
    breaking: bool
    reason: str
    detail: str
    before_sha: str
    after_sha: str
    behind_before: int | None
    ahead_before: int | None
    dirty: bool
    freshness: RepoFreshness

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _git_paths_z(repo_path: Path, *args: str, timeout: float = 10.0) -> list[str] | None:
    try:
        proc = _run_git(repo_path, *args, timeout=timeout, non_interactive=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.split("\0") if p]


def _try_ff_identical_dirty_conflict(
    repo_path: Path,
    *,
    remote: str,
    default_branch: str,
    timeout: float = 20.0,
) -> tuple[bool, str, str]:
    """Losslessly fast-forward when every dirty/untracked colliding path already matches remote/<default>.

    Returns ``(recovered, success_detail, underlying_merge_error)``.
    """
    target_ref = f"{remote}/{default_branch}"
    changed_remote = _git_paths_z(repo_path, "diff", "--name-only", "-z", "HEAD", target_ref, timeout=timeout)
    modified_tracked = _git_paths_z(repo_path, "diff", "--name-only", "-z", "HEAD", timeout=timeout)
    untracked = _git_paths_z(repo_path, "ls-files", "--others", "--exclude-standard", "-z", timeout=timeout)
    if changed_remote is None or modified_tracked is None or untracked is None:
        return (False, "", "")

    changed_set = set(changed_remote)
    colliding_tracked = sorted(set(modified_tracked) & changed_set)
    colliding_untracked = sorted(set(untracked) & changed_set)
    colliding = sorted(set(colliding_tracked) | set(colliding_untracked))
    if not colliding:
        return (False, "", "")

    try:
        repo_resolved = repo_path.resolve()
    except OSError:
        return (False, "", "")

    existing_paths: list[str] = []
    deleted_paths: list[str] = []
    for rel in colliding:
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            return (False, "", "")
        full = repo_path / rel_path
        if full.is_symlink():
            return (False, "", "")
        try:
            ls_proc = _run_git(repo_path, "--literal-pathspecs", "ls-tree", "-z", target_ref, "--", rel, timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            return (False, "", "")
        if ls_proc.returncode != 0:
            return (False, "", "")
        ls_entries = [item for item in ls_proc.stdout.split("\0") if item]

        if not full.exists():
            if ls_entries:
                return (False, "", "")
            deleted_paths.append(rel)
            continue

        if not full.is_file():
            return (False, "", "")
        try:
            if not full.resolve().is_relative_to(repo_resolved):
                return (False, "", "")
        except OSError:
            return (False, "", "")
        if len(ls_entries) != 1 or "\t" not in ls_entries[0]:
            return (False, "", "")
        meta, _tree_path = ls_entries[0].split("\t", 1)
        meta_parts = meta.split()
        if len(meta_parts) != 3:
            return (False, "", "")
        remote_mode, objtype, remote_blob_sha = meta_parts
        if objtype != "blob" or remote_mode not in ("100644", "100755"):
            return (False, "", "")
        try:
            st_mode = full.stat().st_mode
        except OSError:
            return (False, "", "")
        if bool(st_mode & 0o111) != (remote_mode == "100755"):
            return (False, "", "")
        try:
            hash_proc = _run_git(repo_path, "hash-object", "--", rel, timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            return (False, "", "")
        if hash_proc.returncode != 0 or hash_proc.stdout.strip() != remote_blob_sha:
            return (False, "", "")
        existing_paths.append(rel)

    backed_up: list[tuple[str, Path, int]] = []

    def _rollback() -> None:
        for rel, bak, orig_mode in backed_up:
            dest = repo_path / rel
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bak, dest)
                os.chmod(dest, orig_mode)
            except OSError:
                pass
        for rel in deleted_paths:
            dest = repo_path / rel
            try:
                if dest.exists() and not dest.is_symlink():
                    dest.unlink()
            except OSError:
                pass

    with tempfile.TemporaryDirectory(prefix="gf-ff-backup-") as td:
        backup_root = Path(td)
        try:
            for idx, rel in enumerate(existing_paths):
                src = repo_path / rel
                orig_mode = src.stat().st_mode & 0o7777
                bak = backup_root / f"f{idx}"
                shutil.copy2(src, bak)
                backed_up.append((rel, bak, orig_mode))
        except OSError:
            return (False, "", "")

        try:
            for start in range(0, len(colliding_tracked), 200):
                chunk = colliding_tracked[start : start + 200]
                chk = _run_git(repo_path, "--literal-pathspecs", "checkout", "HEAD", "--", *chunk, timeout=timeout)
                if chk.returncode != 0:
                    _rollback()
                    return (False, "", (chk.stderr or chk.stdout or "").strip())
            for rel in colliding_untracked:
                target_file = repo_path / rel
                if target_file.exists() and not target_file.is_symlink():
                    target_file.unlink()
            merge_proc = _run_git(repo_path, "merge", "--ff-only", target_ref, timeout=timeout)
            if merge_proc.returncode != 0:
                _rollback()
                return (False, "", (merge_proc.stderr or merge_proc.stdout or "").strip())
        except (OSError, subprocess.SubprocessError) as exc:
            _rollback()
            return (False, "", f"{type(exc).__name__}: {exc}")

    return (True, f"cleared {len(colliding)} upstream-identical dirty file(s) before fast-forward", "")


def _classify_ff_error(err_text: str) -> str:
    low = (err_text or "").lower()
    if (
        "permission denied" in low
        or "unable to unlink" in low
        or "unable to create file" in low
    ):
        return "permission_denied"
    if (
        "would be overwritten by merge" in low
        or "untracked working tree files" in low
        or "local changes to the following files" in low
    ):
        return "dirty_conflict"
    if "not possible to fast-forward" in low or "non-fast-forward" in low or "cannot fast-forward" in low:
        return "diverged"
    if "refusing to fetch into branch" in low or "checked out at" in low:
        return "checked_out_in_worktree"
    return "pull_failed"


def _format_post_pull_failure(res: Mapping[str, Any]) -> tuple[str, str]:
    conflicts = res.get("conflicts")
    if isinstance(conflicts, list) and conflicts:
        parts: list[str] = []
        for item in conflicts[:5]:
            if isinstance(item, Mapping):
                pkg = str(item.get("package") or "package").strip()
                err = str(item.get("error") or "conflict").strip().splitlines()[0][:160]
                parts.append(f"{pkg}: {err}")
            else:
                parts.append(str(item)[:160])
        return ("stow_conflict", "; ".join(parts))
    err = str(res.get("error") or "post-pull sync failed").strip()
    first_line = err.splitlines()[0][:240] if err else "post-pull sync failed"
    return ("post_pull_failed", first_line)


def auto_pull_repo(
    entry: RepoFreshness,
    *,
    timeout: float = 20.0,
    skip_reason: str = "",
    post_pull_fn: Callable[[Path], Mapping[str, Any]] | None = None,
    force_post_pull: bool = False,
) -> RepoPullResult:
    """Safely fast-forward a behind primary checkout without user approval; flag breaking states only."""
    before_sha = entry.local_default_sha or entry.head_sha
    repo_path = Path(entry.repo_path)

    def _make(
        *,
        action: str,
        breaking: bool,
        reason: str = "",
        detail: str = "",
        freshness: RepoFreshness = entry,
    ) -> RepoPullResult:
        after_sha = freshness.local_default_sha or freshness.head_sha
        return RepoPullResult(
            repo_name=entry.repo_name,
            repo_path=entry.repo_path,
            default_branch=entry.default_branch,
            current_branch=entry.current_branch,
            action=action,
            breaking=breaking,
            reason=reason,
            detail=detail,
            before_sha=before_sha,
            after_sha=after_sha,
            behind_before=entry.behind_count,
            ahead_before=entry.ahead_count,
            dirty=freshness.dirty,
            freshness=freshness,
        )

    def _run_post_pull(freshness: RepoFreshness) -> RepoPullResult | None:
        if post_pull_fn is None:
            return None
        try:
            post_res = post_pull_fn(repo_path)
        except Exception as exc:
            return _make(
                action="failed",
                breaking=True,
                reason="post_pull_failed",
                detail=f"{type(exc).__name__}: {exc}",
                freshness=freshness,
            )
        if isinstance(post_res, Mapping) and post_res.get("ok") is False:
            p_reason, p_detail = _format_post_pull_failure(post_res)
            return _make(
                action="failed",
                breaking=True,
                reason=p_reason,
                detail=p_detail,
                freshness=freshness,
            )
        return None

    if entry.status == "no_remote":
        return _make(action="up_to_date", breaking=False, reason="no_remote")
    if entry.status == "pinned":
        return _make(action="skipped", breaking=False, reason="tag_pinned")
    if entry.status == "error":
        return _make(action="failed", breaking=True, reason="error", detail=entry.fetch_error or "git_error")
    if entry.status == "offline":
        return _make(action="skipped", breaking=False, reason="offline", detail=entry.fetch_error)
    on_default = bool(entry.current_branch and entry.current_branch == entry.default_branch)
    git_dir_for_orphan = _git_dir(repo_path)
    has_orphaned_rebase = bool(
        git_dir_for_orphan is not None and _is_orphaned_rebase_head(repo_path, git_dir_for_orphan)
    )
    needs_post_pull_only = bool(not entry.is_behind and force_post_pull and on_default and post_pull_fn is not None)
    if not entry.is_behind and not needs_post_pull_only and not has_orphaned_rebase:
        return _make(action="up_to_date", breaking=False)
    if entry.is_behind and skip_reason:
        return _make(action="skipped", breaking=False, reason=skip_reason)
    if entry.is_behind and not entry.remote_sha:
        return _make(
            action="failed",
            breaking=True,
            reason="error",
            detail=f"missing ref {entry.remote}/{entry.default_branch}",
        )

    with contextlib.ExitStack() as lock_stack:
        if not lock_stack.enter_context(repo_git_lock(repo_path, blocking=False)):
            return _make(
                action="skipped",
                breaking=False,
                reason="repo_locked",
                detail="repository git lock is held by another operation",
            )

        if has_orphaned_rebase and not skip_reason and git_dir_for_orphan is not None:
            if _is_orphaned_rebase_head(repo_path, git_dir_for_orphan):
                try:
                    os.unlink(git_dir_for_orphan / "REBASE_HEAD")
                except OSError:
                    pass

        if not entry.is_behind:
            if needs_post_pull_only:
                post_err = _run_post_pull(entry)
                if post_err is not None:
                    return post_err
            return _make(action="up_to_date", breaking=False)

        in_prog = _git_in_progress_op(repo_path)
        if in_prog:
            return _make(
                action="blocked",
                breaking=True,
                reason="git_operation_in_progress",
                detail=f"{in_prog} in progress",
            )

        if entry.ahead_count is not None and entry.ahead_count > 0:
            return _make(
                action="blocked",
                breaking=True,
                reason="diverged",
                detail=(
                    f"local {entry.default_branch} diverged from {entry.remote}/{entry.default_branch} "
                    f"(ahead {entry.ahead_count}, behind {entry.behind_count})"
                ),
            )

        if on_default:
            if _git_has_staged_changes(repo_path):
                return _make(
                    action="blocked",
                    breaking=True,
                    reason="staged_changes",
                    detail="staged changes in index block automatic fast-forward pull",
                )
            repaired_perm_dirs: list[str] = []
            perm_repair_rounds = 0
            max_perm_repair_rounds = 3
            while True:
                try:
                    proc = _run_git(
                        repo_path,
                        "merge",
                        "--ff-only",
                        f"{entry.remote}/{entry.default_branch}",
                        timeout=timeout,
                        non_interactive=True,
                    )
                except subprocess.TimeoutExpired:
                    return _make(
                        action="failed",
                        breaking=True,
                        reason="pull_failed",
                        detail=f"git merge --ff-only timed out after {timeout:.0f}s",
                    )
                except OSError as exc:
                    return _make(
                        action="failed",
                        breaking=True,
                        reason="pull_failed",
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                if proc.returncode == 0:
                    updated = probe_repo_freshness(
                        repo_path,
                        default_branch=entry.default_branch,
                        remote=entry.remote,
                        fetch=False,
                        repo_name=entry.repo_name,
                    )
                    post_err = _run_post_pull(updated)
                    if post_err is not None:
                        return post_err
                    detail = ""
                    if repaired_perm_dirs:
                        detail = f"auto-repaired user-owned permissions ({', '.join(repaired_perm_dirs[:3])})"
                    return _make(action="pulled", breaking=False, detail=detail, freshness=updated)

                raw_err = (proc.stderr or proc.stdout or f"git merge --ff-only exited {proc.returncode}").strip()
                err_reason = _classify_ff_error(raw_err)
                if err_reason == "dirty_conflict":
                    recovered, recovery_detail, underlying_err = _try_ff_identical_dirty_conflict(
                        repo_path,
                        remote=entry.remote,
                        default_branch=entry.default_branch,
                        timeout=timeout,
                    )
                    if recovered:
                        updated = probe_repo_freshness(
                            repo_path,
                            default_branch=entry.default_branch,
                            remote=entry.remote,
                            fetch=False,
                            repo_name=entry.repo_name,
                        )
                        post_err = _run_post_pull(updated)
                        if post_err is not None:
                            return post_err
                        if repaired_perm_dirs:
                            perm_note = f"auto-repaired user-owned permissions ({', '.join(repaired_perm_dirs[:3])})"
                            recovery_detail = f"{perm_note}; {recovery_detail}" if recovery_detail else perm_note
                        return _make(action="pulled", breaking=False, detail=recovery_detail, freshness=updated)
                    if underlying_err:
                        raw_err = underlying_err
                        err_reason = _classify_ff_error(raw_err)
                if err_reason == "permission_denied" and perm_repair_rounds < max_perm_repair_rounds:
                    denied_paths = _extract_permission_denied_paths(raw_err)
                    if denied_paths:
                        fixed_dirs, non_owner, _rejected = _repair_permission_denied_subtrees(
                            repo_path,
                            denied_paths,
                            dry_run=False,
                        )
                        if fixed_dirs and not non_owner:
                            for d in fixed_dirs:
                                if d not in repaired_perm_dirs:
                                    repaired_perm_dirs.append(d)
                            perm_repair_rounds += 1
                            continue
                err_line = " | ".join(ln.strip() for ln in raw_err.splitlines()[:3] if ln.strip())[:240]
                return _make(
                    action="failed",
                    breaking=True,
                    reason=err_reason,
                    detail=err_line or f"git merge --ff-only exited {proc.returncode}",
                )

        if not entry.local_default_sha:
            return _make(
                action="skipped",
                breaking=False,
                reason="detached_head",
                detail=f"no local {entry.default_branch} branch to fast-forward",
            )

        try:
            proc = _run_git(
                repo_path,
                "fetch",
                "--quiet",
                ".",
                f"refs/remotes/{entry.remote}/{entry.default_branch}:refs/heads/{entry.default_branch}",
                timeout=timeout,
                non_interactive=True,
            )
        except subprocess.TimeoutExpired:
            return _make(
                action="failed",
                breaking=True,
                reason="pull_failed",
                detail=f"fast-forward ref update timed out after {timeout:.0f}s",
            )
        except OSError as exc:
            return _make(
                action="failed",
                breaking=True,
                reason="pull_failed",
                detail=f"{type(exc).__name__}: {exc}",
            )
        if proc.returncode != 0:
            raw_err = (proc.stderr or proc.stdout or f"git fetch exited {proc.returncode}").strip()
            err_line = " | ".join(ln.strip() for ln in raw_err.splitlines()[:3] if ln.strip())[:240]
            return _make(
                action="failed",
                breaking=True,
                reason=_classify_ff_error(raw_err),
                detail=err_line or f"git fetch exited {proc.returncode}",
            )
        updated = probe_repo_freshness(
            repo_path,
            default_branch=entry.default_branch,
            remote=entry.remote,
            fetch=False,
            repo_name=entry.repo_name,
        )
        branch_note = f"checked-out branch {entry.current_branch}" if entry.current_branch else "detached HEAD"
        return _make(
            action="pulled",
            breaking=False,
            detail=f"fast-forwarded local {entry.default_branch} without touching {branch_note}",
            freshness=updated,
        )


def summarize_repo_freshness(
    entries: Sequence[RepoFreshness],
    *,
    pull_results: Sequence[RepoPullResult] = (),
) -> dict[str, Any]:
    """Summarize repo freshness entries into a compact JSON-serializable report."""
    dotfiles_entry: RepoFreshness | None = None
    wiki_entry: RepoFreshness | None = None
    for entry in entries:
        leaf = Path(entry.repo_path).name
        if dotfiles_entry is None and (entry.repo_name == "dotfiles" or leaf == "dotfiles"):
            dotfiles_entry = entry
        if wiki_entry is None and (entry.repo_name == "wiki" or leaf == "linroot-wiki-code"):
            wiki_entry = entry

    stale = sorted(
        [e for e in entries if e.is_behind],
        key=lambda e: (-(e.behind_count or 0), e.repo_name),
    )
    diverged = sorted(
        [e for e in entries if e.is_diverged],
        key=lambda e: (-(e.behind_count or 0), e.repo_name),
    )
    errors = sorted([e for e in entries if e.status == "error"], key=lambda e: e.repo_name)
    dirty = sorted([e for e in entries if e.dirty], key=lambda e: e.repo_name)
    offline = sorted([e for e in entries if e.is_offline], key=lambda e: e.repo_name)
    pulled = [r for r in pull_results if r.action == "pulled"]
    breaking = [r for r in pull_results if r.breaking]

    return {
        "total": len(entries),
        "fresh_count": sum(1 for e in entries if e.status == "fresh"),
        "behind_count": len(stale),
        "diverged_count": len(diverged),
        "error_count": len(errors),
        "dirty_count": len(dirty),
        "offline_count": len(offline),
        "no_remote_count": sum(1 for e in entries if e.status == "no_remote"),
        "pinned_count": sum(1 for e in entries if e.status == "pinned"),
        "pulled_count": len(pulled),
        "breaking_count": len(breaking),
        "dotfiles": dotfiles_entry.to_dict() if dotfiles_entry is not None else None,
        "wiki": wiki_entry.to_dict() if wiki_entry is not None else None,
        "stale_repos": [
            {
                "repo_name": e.repo_name,
                "repo_path": e.repo_path,
                "default_branch": e.default_branch,
                "behind_count": e.behind_count,
                "ahead_count": e.ahead_count,
                "dirty": e.dirty,
                "status": e.status,
            }
            for e in stale
        ],
        "diverged_repos": [
            {
                "repo_name": e.repo_name,
                "repo_path": e.repo_path,
                "default_branch": e.default_branch,
                "behind_count": e.behind_count,
                "ahead_count": e.ahead_count,
                "dirty": e.dirty,
            }
            for e in diverged
        ],
        "error_repos": [
            {
                "repo_name": e.repo_name,
                "repo_path": e.repo_path,
                "fetch_error": e.fetch_error,
            }
            for e in errors
        ],
        "dirty_repos": [e.repo_name for e in dirty],
        "offline_repos": [
            {
                "repo_name": e.repo_name,
                "repo_path": e.repo_path,
                "fetch_error": e.fetch_error,
                "behind_count": e.behind_count,
            }
            for e in offline
        ],
        "pulled_repos": [r.to_dict() for r in pulled],
        "breaking_repos": [r.to_dict() for r in breaking],
        "repos": [e.to_dict() for e in entries],
    }


def _utc_compact_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _truncate_git_error(raw_err: str, fallback: str) -> str:
    cleaned = " | ".join(ln.strip() for ln in (raw_err or "").splitlines()[:3] if ln.strip())
    return cleaned[:240] if cleaned else fallback


@dataclass(frozen=True)
class RepoHealResult:
    """Outcome of attempting explicit recovery on a local primary checkout."""

    repo_name: str
    repo_path: str
    default_branch: str
    current_branch: str
    action: str
    reason: str
    detail: str
    dry_run: bool
    before_sha: str
    after_sha: str
    actions_taken: tuple[str, ...]
    chmod_dirs: tuple[str, ...]
    non_owner_dirs: tuple[dict[str, Any], ...]
    removed_rebase_head: bool
    stash_ref: str
    backup_branch: str
    backup_sha: str
    freshness: RepoFreshness

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["actions_taken"] = list(self.actions_taken)
        data["chmod_dirs"] = list(self.chmod_dirs)
        data["non_owner_dirs"] = [dict(item) for item in self.non_owner_dirs]
        return data


_PERM_QUOTED_RE = re.compile(
    r"(?:unlink(?:\s+old)?|remove|create(?:\s+file|\s+directory(?:\s+at)?)?|open|write|rename)\s+['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_PERM_UNQUOTED_RE = re.compile(
    r"(?:create(?:\s+file|\s+directory(?:\s+at)?)|unlink(?:\s+old)?|remove|open|write)\s+([^:'\"]+?):\s*permission denied",
    re.IGNORECASE,
)
_PERM_GENERIC_RE = re.compile(
    r"^(?:error:\s*|fatal:\s*|warning:\s*)?['\"]?([^:'\"]+?)['\"]?:\s*permission denied",
    re.IGNORECASE,
)
_PERM_FALLBACK_QUOTED_RE = re.compile(
    r"['\"]([^'\"]+)['\"]:\s*permission denied",
    re.IGNORECASE,
)


def _extract_permission_denied_paths(err_text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for line in (err_text or "").splitlines():
        if "permission denied" not in line.lower():
            continue
        stripped = line.strip()
        cand = ""
        for pat in (_PERM_QUOTED_RE, _PERM_UNQUOTED_RE, _PERM_GENERIC_RE, _PERM_FALLBACK_QUOTED_RE):
            m = pat.search(stripped)
            if m:
                cand = m.group(1).strip()
                break
        if cand and cand not in seen:
            seen.add(cand)
            found.append(cand)
    return found


def _resolve_confined_subtree(repo_path: Path, raw_rel_path: str) -> tuple[Path, bool] | None:
    if not raw_rel_path or "\x00" in raw_rel_path:
        return None
    try:
        repo_root = repo_path.resolve()
    except OSError:
        return None
    raw = Path(raw_rel_path)
    if raw.is_absolute():
        return None
    parts = [p for p in raw.parts if p not in ("", ".")]
    if not parts:
        return None
    if any(p == ".." or p == ".git" for p in parts):
        return None
    cur = repo_root
    for part in parts:
        cur = cur / part
        try:
            if os.path.islink(cur):
                return None
        except OSError:
            return None
    try:
        target_resolved = cur.resolve()
        if not target_resolved.is_relative_to(repo_root):
            return None
    except OSError:
        return None
    if len(parts) == 1:
        return (repo_root, False)
    subtree = repo_root / parts[0]
    try:
        if os.path.islink(subtree) or not subtree.is_dir():
            return None
        subtree_resolved = subtree.resolve()
        if not subtree_resolved.is_relative_to(repo_root) or subtree_resolved == repo_root:
            return None
    except OSError:
        return None
    return (subtree_resolved, True)


def _repair_permission_denied_subtrees(
    repo_path: Path,
    raw_paths: Sequence[str],
    *,
    dry_run: bool = False,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    try:
        repo_root = repo_path.resolve()
    except OSError:
        return ([], [], list(raw_paths))
    euid = os.geteuid()
    chmod_dirs: list[str] = []
    seen_chmod: set[str] = set()
    non_owner_dirs: list[dict[str, Any]] = []
    seen_non_owner: set[str] = set()
    rejected_paths: list[str] = []
    seen_subtrees: set[tuple[Path, bool]] = set()

    def _inspect_dir(dir_path: Path) -> None:
        try:
            st = os.lstat(dir_path)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return
        try:
            resolved_dir = dir_path.resolve()
            if not resolved_dir.is_relative_to(repo_root):
                return
            rel_dir = "." if resolved_dir == repo_root else resolved_dir.relative_to(repo_root).as_posix()
        except OSError:
            return
        if rel_dir == ".git" or rel_dir.startswith(".git/"):
            return
        if st.st_uid == euid:
            if not (st.st_mode & stat.S_IWUSR):
                if rel_dir not in seen_chmod:
                    seen_chmod.add(rel_dir)
                    chmod_dirs.append(rel_dir)
                if not dry_run:
                    try:
                        os.chmod(dir_path, st.st_mode | stat.S_IWUSR)
                    except OSError:
                        if rel_dir not in seen_non_owner:
                            seen_non_owner.add(rel_dir)
                            non_owner_dirs.append({"path": rel_dir, "owner_uid": int(st.st_uid)})
        elif not (st.st_mode & stat.S_IWOTH):
            if rel_dir not in seen_non_owner:
                seen_non_owner.add(rel_dir)
                non_owner_dirs.append({"path": rel_dir, "owner_uid": int(st.st_uid)})

    for raw_p in raw_paths:
        resolved_item = _resolve_confined_subtree(repo_root, raw_p)
        if resolved_item is None:
            rejected_paths.append(raw_p)
            continue
        if resolved_item in seen_subtrees:
            continue
        seen_subtrees.add(resolved_item)
        subtree, recursive = resolved_item
        if not recursive:
            _inspect_dir(subtree)
            continue
        for dirpath, dirnames, _filenames in os.walk(subtree, topdown=True, followlinks=False):
            dp = Path(dirpath)
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if d != ".git" and not os.path.islink(dp / d)
            ]
            _inspect_dir(dp)

    return (chmod_dirs, non_owner_dirs, rejected_paths)


def _strip_porcelain_path(raw: str) -> str:
    txt = raw.strip()
    if len(txt) >= 2 and txt[0] == '"' and txt[-1] == '"':
        txt = txt[1:-1]
    return txt


def _detect_dry_run_pull_blockers(repo_path: Path, entry: RepoFreshness) -> dict[str, Any]:
    result: dict[str, Any] = {
        "permission_paths": [],
        "dirty_conflict": False,
        "has_untracked_conflict": False,
        "conflicting_paths": [],
    }
    if not entry.remote_sha or not entry.head_sha:
        return result
    try:
        repo_root = repo_path.resolve()
    except OSError:
        return result
    try:
        diff_proc = _run_git(
            repo_path,
            "diff",
            "--name-only",
            f"HEAD..{entry.remote}/{entry.default_branch}",
            timeout=10.0,
        )
        if diff_proc.returncode != 0:
            return result
        incoming_paths = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        return result

    if not incoming_paths:
        return result

    euid = os.geteuid()
    perm_paths: list[str] = []
    seen_perm: set[str] = set()
    for rel in incoming_paths:
        raw = Path(rel)
        if raw.is_absolute() or any(p in ("..", ".git") for p in raw.parts):
            continue
        cur = repo_root / raw
        parent = cur.parent
        while parent != repo_root and parent.is_relative_to(repo_root):
            try:
                if os.path.lexists(parent) and not os.path.islink(parent):
                    st = os.lstat(parent)
                    if stat.S_ISDIR(st.st_mode):
                        unwritable = (
                            (st.st_uid == euid and not (st.st_mode & stat.S_IWUSR))
                            or (st.st_uid != euid and not (st.st_mode & stat.S_IWOTH))
                        )
                        if unwritable and rel not in seen_perm:
                            seen_perm.add(rel)
                            perm_paths.append(rel)
                            break
            except OSError:
                break
            parent = parent.parent
    result["permission_paths"] = perm_paths

    try:
        st_proc = _run_git(repo_path, "status", "--porcelain", "--untracked-files=all", timeout=10.0)
        if st_proc.returncode != 0:
            return result
    except (OSError, subprocess.SubprocessError):
        return result

    tracked_dirty: set[str] = set()
    untracked: set[str] = set()
    for line in st_proc.stdout.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        rest = line[3:]
        if " -> " in rest:
            left, right = rest.split(" -> ", 1)
            paths = (_strip_porcelain_path(left), _strip_porcelain_path(right))
        else:
            paths = (_strip_porcelain_path(rest),)
        if xy == "??":
            untracked.update(p for p in paths if p)
        else:
            tracked_dirty.update(p for p in paths if p)

    incoming_set = set(incoming_paths)
    tracked_hits = sorted(incoming_set & tracked_dirty)
    untracked_hits = sorted(incoming_set & untracked)
    if tracked_hits or untracked_hits:
        result["dirty_conflict"] = True
        result["has_untracked_conflict"] = bool(untracked_hits)
        result["conflicting_paths"] = sorted(set(tracked_hits) | set(untracked_hits))
    return result


def _format_non_owner_dirs(non_owner_dirs: Sequence[Mapping[str, Any]]) -> str:
    return ", ".join(f"{item['path']} (uid {item['owner_uid']})" for item in non_owner_dirs[:5])


def git_head_commit_timestamp(repo_path: Path, *, timeout: float = 5.0) -> float | None:
    try:
        proc = _run_git(repo_path, "log", "-1", "--format=%ct", "HEAD", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


def heal_repo(
    entry: RepoFreshness,
    *,
    stash_conflicts: bool = False,
    backup_diverged: bool = False,
    dry_run: bool = False,
    timeout: float = 30.0,
    post_pull_fn: Callable[[Path], Mapping[str, Any]] | None = None,
) -> RepoHealResult:
    """Attempt explicit, bounded recovery on a blocked local primary checkout."""
    repo_path = Path(entry.repo_path)
    if not dry_run:
        with repo_git_lock(repo_path, blocking=True, timeout_s=min(5.0, float(timeout))) as locked:
            if not locked:
                sha = entry.local_default_sha or entry.head_sha
                return RepoHealResult(
                    repo_name=entry.repo_name,
                    repo_path=entry.repo_path,
                    default_branch=entry.default_branch,
                    current_branch=entry.current_branch,
                    action="skipped",
                    reason="repo_locked",
                    detail="repository git lock is held by another operation",
                    dry_run=dry_run,
                    before_sha=sha,
                    after_sha=sha,
                    actions_taken=(),
                    chmod_dirs=(),
                    non_owner_dirs=(),
                    removed_rebase_head=False,
                    stash_ref="",
                    backup_branch="",
                    backup_sha="",
                    freshness=entry,
                )
            return _heal_repo_impl(
                entry,
                stash_conflicts=stash_conflicts,
                backup_diverged=backup_diverged,
                dry_run=dry_run,
                timeout=timeout,
                post_pull_fn=post_pull_fn,
            )
    return _heal_repo_impl(
        entry,
        stash_conflicts=stash_conflicts,
        backup_diverged=backup_diverged,
        dry_run=dry_run,
        timeout=timeout,
        post_pull_fn=post_pull_fn,
    )


def _heal_repo_impl(
    entry: RepoFreshness,
    *,
    stash_conflicts: bool = False,
    backup_diverged: bool = False,
    dry_run: bool = False,
    timeout: float = 30.0,
    post_pull_fn: Callable[[Path], Mapping[str, Any]] | None = None,
) -> RepoHealResult:
    repo_path = Path(entry.repo_path)
    before_sha = entry.local_default_sha or entry.head_sha
    on_default = bool(entry.current_branch and entry.current_branch == entry.default_branch)

    actions_taken: list[str] = []
    chmod_dirs: list[str] = []
    non_owner_dirs: list[dict[str, Any]] = []
    removed_rebase_head = False
    stash_ref = ""
    backup_branch = ""
    backup_sha = ""

    def _make(
        *,
        action: str,
        reason: str = "",
        detail: str = "",
        freshness: RepoFreshness = entry,
    ) -> RepoHealResult:
        after_sha = freshness.local_default_sha or freshness.head_sha
        return RepoHealResult(
            repo_name=entry.repo_name,
            repo_path=entry.repo_path,
            default_branch=entry.default_branch,
            current_branch=entry.current_branch,
            action=action,
            reason=reason,
            detail=detail,
            dry_run=dry_run,
            before_sha=before_sha,
            after_sha=after_sha,
            actions_taken=tuple(actions_taken),
            chmod_dirs=tuple(chmod_dirs),
            non_owner_dirs=tuple(non_owner_dirs),
            removed_rebase_head=removed_rebase_head,
            stash_ref=stash_ref,
            backup_branch=backup_branch,
            backup_sha=backup_sha,
            freshness=freshness,
        )

    def _run_post_pull(freshness: RepoFreshness) -> RepoHealResult | None:
        if post_pull_fn is None or dry_run:
            return None
        try:
            post_res = post_pull_fn(repo_path)
        except Exception as exc:
            return _make(
                action="failed",
                reason="post_pull_failed",
                detail=f"{type(exc).__name__}: {exc}",
                freshness=freshness,
            )
        if isinstance(post_res, Mapping) and post_res.get("ok") is False:
            p_reason, p_detail = _format_post_pull_failure(post_res)
            return _make(
                action="failed",
                reason=p_reason,
                detail=p_detail,
                freshness=freshness,
            )
        return None

    def _reprobe() -> RepoFreshness:
        return probe_repo_freshness(
            repo_path,
            default_branch=entry.default_branch,
            remote=entry.remote,
            fetch=False,
            repo_name=entry.repo_name,
        )

    if entry.status == "no_remote":
        return _make(action="skipped", reason="no_remote")
    if entry.status == "pinned":
        return _make(action="skipped", reason="tag_pinned")
    if entry.status == "offline":
        return _make(action="skipped", reason="offline", detail=entry.fetch_error)
    if entry.status == "error":
        return _make(action="failed", reason="error", detail=entry.fetch_error or "git_error")

    in_prog = _git_in_progress_op(repo_path)
    if in_prog:
        return _make(
            action="skipped",
            reason="git_operation_in_progress",
            detail=f"{in_prog} in progress",
        )
    git_dir = _git_dir(repo_path)
    if git_dir is not None and os.path.lexists(git_dir / "REBASE_HEAD"):
        if not _is_orphaned_rebase_head(repo_path, git_dir):
            return _make(
                action="skipped",
                reason="git_operation_in_progress",
                detail="rebase in progress",
            )
        actions_taken.append("remove_orphaned_rebase_head")
        if not dry_run:
            try:
                os.unlink(git_dir / "REBASE_HEAD")
                removed_rebase_head = True
            except OSError as exc:
                return _make(
                    action="failed",
                    reason="rebase_head_remove_failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
        if not entry.is_behind:
            if dry_run:
                return _make(
                    action="would_heal",
                    reason="orphaned_rebase_head",
                    detail="would remove orphaned .git/REBASE_HEAD",
                )
            return _make(
                action="healed",
                reason="orphaned_rebase_head",
                detail="removed orphaned .git/REBASE_HEAD",
                freshness=_reprobe(),
            )

    if not entry.is_behind:
        return _make(action="up_to_date")
    if not entry.remote_sha:
        return _make(
            action="failed",
            reason="error",
            detail=f"missing ref {entry.remote}/{entry.default_branch}",
        )

    if entry.ahead_count is not None and entry.ahead_count > 0:
        if not backup_diverged:
            return _make(
                action="skipped",
                reason="diverged",
                detail=(
                    f"local {entry.default_branch} diverged from {entry.remote}/{entry.default_branch} "
                    f"(ahead {entry.ahead_count}, behind {entry.behind_count}); pass --backup-diverged to back up and reset"
                ),
            )
        if not on_default:
            return _make(
                action="skipped",
                reason="diverged_not_on_default",
                detail=f"current branch {entry.current_branch or 'DETACHED'} is not {entry.default_branch}",
            )
        if entry.dirty or _git_is_dirty(repo_path) or _git_has_staged_changes(repo_path):
            return _make(
                action="skipped",
                reason="diverged_dirty",
                detail="working tree or index is dirty; refusing --backup-diverged reset",
            )
        target_head = _git_rev_parse(repo_path, "HEAD") or entry.head_sha
        if not target_head:
            return _make(action="failed", reason="error", detail="unable to resolve HEAD for backup branch")
        safe_branch = entry.default_branch.replace("/", "-")
        base_backup = f"backup/auto-heal-{safe_branch}-{target_head[:12]}"
        candidate_backup = base_backup
        existing_sha = _git_rev_parse(repo_path, f"refs/heads/{candidate_backup}")
        if existing_sha and existing_sha != target_head:
            candidate_backup = f"{base_backup}-{_utc_compact_stamp()}"
            if _git_rev_parse(repo_path, f"refs/heads/{candidate_backup}") not in ("", target_head):
                return _make(
                    action="failed",
                    reason="backup_branch_collision",
                    detail=f"backup branch {candidate_backup} already points to a different commit",
                )
        backup_branch = candidate_backup
        backup_sha = target_head
        actions_taken.append(f"create_backup_branch:{backup_branch}")
        actions_taken.append(f"reset_hard:{entry.remote}/{entry.default_branch}")
        if dry_run:
            return _make(
                action="would_heal",
                reason="diverged_backup_reset",
                detail=f"would back up HEAD to {backup_branch} and reset to {entry.remote}/{entry.default_branch}",
            )
        if _git_rev_parse(repo_path, f"refs/heads/{backup_branch}") != target_head:
            try:
                br_proc = _run_git(repo_path, "branch", backup_branch, target_head, timeout=timeout)
            except (OSError, subprocess.SubprocessError) as exc:
                return _make(
                    action="failed",
                    reason="backup_branch_failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
            if br_proc.returncode != 0:
                raw_err = (br_proc.stderr or br_proc.stdout or f"git branch exited {br_proc.returncode}").strip()
                return _make(
                    action="failed",
                    reason="backup_branch_failed",
                    detail=_truncate_git_error(raw_err, "git branch failed"),
                )
        if _git_rev_parse(repo_path, f"refs/heads/{backup_branch}") != target_head:
            return _make(
                action="failed",
                reason="backup_branch_verify_failed",
                detail=f"backup branch {backup_branch} does not match HEAD {target_head[:12]}",
            )
        try:
            rst_proc = _run_git(
                repo_path,
                "reset",
                "--hard",
                f"{entry.remote}/{entry.default_branch}",
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return _make(
                action="failed",
                reason="reset_failed",
                detail=f"{type(exc).__name__}: {exc}",
            )
        if rst_proc.returncode != 0:
            raw_err = (rst_proc.stderr or rst_proc.stdout or f"git reset exited {rst_proc.returncode}").strip()
            return _make(
                action="failed",
                reason="reset_failed",
                detail=_truncate_git_error(raw_err, "git reset --hard failed"),
            )
        updated = _reprobe()
        post_err = _run_post_pull(updated)
        if post_err is not None:
            return post_err
        return _make(
            action="healed",
            reason="diverged_backup_reset",
            detail=f"backed up HEAD to {backup_branch} and reset to {entry.remote}/{entry.default_branch}",
            freshness=updated,
        )

    if not on_default:
        if not entry.local_default_sha:
            return _make(
                action="skipped",
                reason="detached_head",
                detail=f"detached HEAD behind {entry.remote}/{entry.default_branch} with no local {entry.default_branch} branch",
            )
        if dry_run:
            actions_taken.append("ff_update_default_ref")
            return _make(
                action="would_heal" if removed_rebase_head or "remove_orphaned_rebase_head" in actions_taken else "would_pull",
                reason="orphaned_rebase_head" if "remove_orphaned_rebase_head" in actions_taken else "behind",
                detail=f"would fast-forward local {entry.default_branch} without touching checked-out branch",
            )
        pull_res = auto_pull_repo(entry, timeout=timeout)
        if pull_res.action == "pulled":
            healed = removed_rebase_head
            return _make(
                action="healed" if healed else "pulled",
                reason="orphaned_rebase_head" if healed else "",
                detail=pull_res.detail,
                freshness=pull_res.freshness,
            )
        return _make(
            action="failed",
            reason=pull_res.reason,
            detail=pull_res.detail,
            freshness=pull_res.freshness,
        )

    if _git_has_staged_changes(repo_path):
        return _make(
            action="skipped",
            reason="staged_changes",
            detail="staged changes in index block fast-forward pull",
        )

    if dry_run:
        blockers = _detect_dry_run_pull_blockers(repo_path, entry)
        planned_reasons: list[str] = []
        if "remove_orphaned_rebase_head" in actions_taken:
            planned_reasons.append("orphaned_rebase_head")
        perm_paths = blockers["permission_paths"]
        if perm_paths:
            planned_chmod, planned_non_owner, _rejected = _repair_permission_denied_subtrees(
                repo_path,
                perm_paths,
                dry_run=True,
            )
            chmod_dirs.extend(planned_chmod)
            non_owner_dirs.extend(planned_non_owner)
            if non_owner_dirs:
                return _make(
                    action="failed",
                    reason="permission_denied_non_owner",
                    detail=f"non-user-owned directories block pull: {_format_non_owner_dirs(non_owner_dirs)}",
                )
            if chmod_dirs:
                actions_taken.append("chmod_u_w")
                planned_reasons.append("permission_denied")
        if blockers["dirty_conflict"]:
            if not stash_conflicts:
                return _make(
                    action="skipped",
                    reason="dirty_conflict",
                    detail="dirty/untracked files conflict with incoming changes; pass --stash-conflicts to stash and retry",
                )
            actions_taken.append("stash_conflicts_untracked" if blockers["has_untracked_conflict"] else "stash_conflicts")
            planned_reasons.append("dirty_conflict")
        actions_taken.append("pull_ff_only")
        if planned_reasons:
            return _make(
                action="would_heal",
                reason=planned_reasons[0],
                detail=f"would run: {', '.join(actions_taken)}",
            )
        return _make(
            action="would_pull",
            reason="behind",
            detail=f"would run git merge --ff-only {entry.remote}/{entry.default_branch}",
        )

    healed_reason = "orphaned_rebase_head" if removed_rebase_head else ""
    stashed_once = False
    stash_msg = ""
    chmod_rounds = 0
    for _attempt in range(5):
        try:
            proc = _run_git(
                repo_path,
                "merge",
                "--ff-only",
                f"{entry.remote}/{entry.default_branch}",
                timeout=timeout,
                non_interactive=True,
            )
        except subprocess.TimeoutExpired:
            return _make(
                action="failed",
                reason="pull_failed",
                detail=f"git merge --ff-only timed out after {timeout:.0f}s",
            )
        except OSError as exc:
            return _make(
                action="failed",
                reason="pull_failed",
                detail=f"{type(exc).__name__}: {exc}",
            )
        if proc.returncode == 0:
            updated = _reprobe()
            post_err = _run_post_pull(updated)
            if post_err is not None:
                return post_err
            if healed_reason or actions_taken:
                detail_parts: list[str] = []
                if removed_rebase_head:
                    detail_parts.append("removed orphaned .git/REBASE_HEAD")
                if chmod_dirs:
                    detail_parts.append(f"chmod u+w on {len(chmod_dirs)} dir(s)")
                if stash_msg:
                    detail_parts.append(f"stashed conflicts as {stash_msg}")
                return _make(
                    action="healed",
                    reason=healed_reason or "healed",
                    detail="; ".join(detail_parts),
                    freshness=updated,
                )
            return _make(action="pulled", freshness=updated)

        raw_err = "\n".join(part for part in (proc.stderr, proc.stdout) if part).strip()
        if not raw_err:
            raw_err = f"git merge --ff-only exited {proc.returncode}"

        if "permission denied" in raw_err.lower() and chmod_rounds < 3:
            chmod_rounds += 1
            perm_paths = _extract_permission_denied_paths(raw_err)
            fixed_dirs, bad_owners, _rejected = _repair_permission_denied_subtrees(
                repo_path,
                perm_paths,
                dry_run=False,
            )
            for d in fixed_dirs:
                if d not in chmod_dirs:
                    chmod_dirs.append(d)
            for item in bad_owners:
                if item not in non_owner_dirs:
                    non_owner_dirs.append(item)
            if bad_owners:
                return _make(
                    action="failed",
                    reason="permission_denied_non_owner",
                    detail=f"non-user-owned directories block pull: {_format_non_owner_dirs(non_owner_dirs)}",
                )
            if fixed_dirs:
                if "chmod_u_w" not in actions_taken:
                    actions_taken.append("chmod_u_w")
                healed_reason = healed_reason or "permission_denied_chmod"
                continue
            return _make(
                action="failed",
                reason="permission_denied",
                detail=_truncate_git_error(raw_err, "permission denied outside safe repo subtree"),
            )

        err_kind = _classify_ff_error(raw_err)
        if err_kind == "dirty_conflict":
            if not stash_conflicts:
                return _make(
                    action="skipped",
                    reason="dirty_conflict",
                    detail="dirty/untracked files conflict with incoming changes; pass --stash-conflicts to stash and retry",
                )
            if stashed_once:
                return _make(
                    action="failed",
                    reason="dirty_conflict",
                    detail=_truncate_git_error(raw_err, "dirty conflict persisted after stash"),
                )
            needs_untracked = "untracked working tree files" in raw_err.lower()
            prev_stash = _git_rev_parse(repo_path, "stash@{0}")
            stash_msg = f"factory-auto-heal-{_utc_compact_stamp()}"
            stash_args = ["stash", "push"]
            if needs_untracked:
                stash_args.append("-u")
            stash_args.extend(["-m", stash_msg])
            try:
                st_proc = _run_git(repo_path, *stash_args, timeout=timeout)
            except (OSError, subprocess.SubprocessError) as exc:
                return _make(
                    action="failed",
                    reason="stash_failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
            st_out = "\n".join(part for part in (st_proc.stdout, st_proc.stderr) if part).strip()
            if st_proc.returncode != 0:
                return _make(
                    action="failed",
                    reason="stash_failed",
                    detail=_truncate_git_error(st_out or f"git stash exited {st_proc.returncode}", "git stash push failed"),
                )
            new_stash = _git_rev_parse(repo_path, "stash@{0}")
            if "no local changes to save" in st_out.lower() or not new_stash or new_stash == prev_stash:
                return _make(
                    action="failed",
                    reason="stash_failed",
                    detail=_truncate_git_error(
                        st_out or "git stash push did not create a new stash entry",
                        "git stash push did not create a new stash entry",
                    ),
                )
            stashed_once = True
            stash_ref = "stash@{0}"
            actions_taken.append("stash_conflicts_untracked" if needs_untracked else "stash_conflicts")
            healed_reason = healed_reason or "dirty_conflict_stashed"
            continue

        return _make(
            action="failed",
            reason=err_kind,
            detail=_truncate_git_error(raw_err, f"git merge --ff-only exited {proc.returncode}"),
        )

    return _make(
        action="failed",
        reason="pull_failed",
        detail="exceeded maximum heal retry attempts",
    )


def summarize_repo_heal(
    results: Sequence[RepoHealResult],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Summarize repo heal results into a JSON-serializable report."""
    healed = [r for r in results if r.action == "healed"]
    pulled = [r for r in results if r.action == "pulled"]
    would_heal = [r for r in results if r.action in ("would_heal", "would_pull")]
    up_to_date = [r for r in results if r.action == "up_to_date"]
    skipped = [r for r in results if r.action == "skipped"]
    failed = [r for r in results if r.action == "failed"]
    return {
        "summary": {
            "ok": len(failed) == 0,
            "dry_run": dry_run,
            "total": len(results),
            "healed_count": len(healed),
            "pulled_count": len(pulled),
            "would_heal_count": len(would_heal),
            "up_to_date_count": len(up_to_date),
            "skipped_count": len(skipped),
            "failed_count": len(failed),
        },
        "results": [r.to_dict() for r in results],
    }


def format_heal_repos_text(report: Mapping[str, Any]) -> str:
    """Format a fleet heal-repos report for terminal display."""
    summary = report.get("summary") or {}
    results = report.get("results") or []
    lines: list[str] = []
    mode = "DRY-RUN " if summary.get("dry_run") else ""
    lines.append(
        f"{mode}heal-repos: total={summary.get('total', 0)} "
        f"healed={summary.get('healed_count', 0)} "
        f"pulled={summary.get('pulled_count', 0)} "
        f"would_heal={summary.get('would_heal_count', 0)} "
        f"up_to_date={summary.get('up_to_date_count', 0)} "
        f"skipped={summary.get('skipped_count', 0)} "
        f"failed={summary.get('failed_count', 0)}"
    )
    for item in results:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("repo_name") or item.get("repo_path") or "?")
        action = str(item.get("action") or "?")
        reason = str(item.get("reason") or "")
        detail = str(item.get("detail") or "")
        header = f"  {name}: {action}"
        if reason:
            header = f"{header} ({reason})"
        if detail:
            header = f"{header} - {detail}"
        lines.append(header)
        chmod_dirs = item.get("chmod_dirs") or []
        if chmod_dirs:
            lines.append(f"    chmod u+w: {len(chmod_dirs)} dir(s)")
        non_owner = item.get("non_owner_dirs") or []
        if non_owner:
            lines.append(f"    non-owner: {_format_non_owner_dirs(non_owner)}")
        if item.get("stash_ref"):
            lines.append(f"    stash: {item['stash_ref']}")
        if item.get("backup_branch"):
            lines.append(f"    backup: {item['backup_branch']}")
    if "alerts_resolved" in report or "alerts_opened" in report:
        lines.append(
            f"  alerts: opened={report.get('alerts_opened', 0)} resolved={report.get('alerts_resolved', 0)}"
        )
    return "\n".join(lines)
