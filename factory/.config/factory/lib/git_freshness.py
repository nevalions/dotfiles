"""Git freshness probing, safe fast-forward auto-pull, origin/<default> base resolution, and ephemeral read worktrees."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import asdict, dataclass, replace
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Sequence


def _git_env(*, non_interactive: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    if non_interactive:
        env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    repo_path: Path,
    *args: str,
    timeout: float = 10.0,
    non_interactive: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(non_interactive=non_interactive),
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


def _git_in_progress_op(repo_path: Path) -> str:
    """Return active git state-machine op name if merge/rebase/cherry-pick/revert/bisect is in progress."""
    try:
        proc = _run_git(repo_path, "rev-parse", "--git-dir", timeout=5.0)
        if proc.returncode != 0 or not proc.stdout.strip():
            return ""
        raw_dir = Path(proc.stdout.strip())
        git_dir = raw_dir if raw_dir.is_absolute() else (repo_path / raw_dir)
    except (OSError, subprocess.SubprocessError):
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
        if (git_dir / name).exists():
            return label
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


def _resolve_repo_hint(entry: str | Path, home: Path) -> Path:
    raw = str(entry or "").strip()
    if "/" in raw or raw.startswith("~") or raw.startswith("."):
        return Path(raw).expanduser()
    if raw in ("dotfiles", "ansible"):
        return home / raw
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

    code_dir = base_home / "code"
    if code_dir.is_dir():
        try:
            children = sorted(code_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for child in children:
            if child.is_dir() and not child.name.startswith("."):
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


def probe_local_repo_freshness(
    *,
    repos: Sequence[str | Path | tuple[str, Path]] | None = None,
    extra_repos: Sequence[str | Path] = (),
    wiki_dir: str | Path | None = None,
    fetch: bool = False,
    fetch_timeout: float = 15.0,
    home: Path | None = None,
    max_workers: int = 4,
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
                p_raw = _resolve_repo_hint(entry, base_home)
                name = p_raw.name or str(entry)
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

    if fetch and len(targets) > 1:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets)))) as pool:
            futs = [
                pool.submit(
                    probe_repo_freshness,
                    path,
                    fetch=True,
                    fetch_timeout=fetch_timeout,
                    repo_name=name,
                )
                for name, path in targets
            ]
            return [fut.result() for fut in futs]

    return [
        probe_repo_freshness(
            path,
            fetch=fetch,
            fetch_timeout=fetch_timeout,
            repo_name=name,
        )
        for name, path in targets
    ]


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
    if not entry.is_behind:
        if force_post_pull and on_default and post_pull_fn is not None:
            post_err = _run_post_pull(entry)
            if post_err is not None:
                return post_err
        return _make(action="up_to_date", breaking=False)
    if skip_reason:
        return _make(action="skipped", breaking=False, reason=skip_reason)
    if not entry.remote_sha:
        return _make(
            action="failed",
            breaking=True,
            reason="error",
            detail=f"missing ref {entry.remote}/{entry.default_branch}",
        )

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
        if proc.returncode != 0:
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
                    return _make(action="pulled", breaking=False, detail=recovery_detail, freshness=updated)
                if underlying_err:
                    raw_err = underlying_err
                    err_reason = _classify_ff_error(raw_err)
            err_line = " | ".join(ln.strip() for ln in raw_err.splitlines()[:3] if ln.strip())[:240]
            return _make(
                action="failed",
                breaking=True,
                reason=err_reason,
                detail=err_line or f"git merge --ff-only exited {proc.returncode}",
            )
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
        return _make(action="pulled", breaking=False, freshness=updated)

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
