"""Repository delivery policy resolution and worktree include helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from urllib.parse import urlparse

VALID_DELIVERY_STYLES = (
    "server_pr_ship",
    "pr_ci",
    "local_squash_no_ci",
    "local_squash",
)

VALID_REQUESTED_MODES = (
    "auto",
    "local-only",
    "commit-only",
    "pr",
    "deliver",
)

_SHIP_DOC_RE = re.compile(
    r"(?:"
    r"scripts/ship\.sh"
    r"|\bserver-side\s+(?:pr\s+)?(?:merge|squash)\b"
    r"|\bserver_pr_ship\b"
    r")",
    re.IGNORECASE,
)

_NO_CI_RE = re.compile(
    r"\b(?:"
    r"has\s+no\s+ci(?:\s*,?\s*intentionally)?"
    r"|intentionally\s+(?:has\s+)?no[\s-]+ci"
    r"|no[\s-]+ci\s*,?\s*intentionally"
    r"|intentional\s+no[\s-]+ci"
    r"|no\s+ci\s+by\s+design"
    r"|no[\s-]+ci\s+(?:policy|repo|repository)"
    r")\b",
    re.IGNORECASE,
)

_PYTEST_SECTION_RE = re.compile(r"^\[tool\.pytest\.ini_options\]\s*$", re.MULTILINE)

_ON_HEADER_RE = re.compile(r"""^(?:['"]?on['"]?)\s*:\s*(.*)$""", re.IGNORECASE)


@dataclass
class RepoPolicy:
    """Resolved delivery and validation policy for a git repository."""

    repo_root: str
    repo_name: str
    default_branch: str
    delivery_style: str
    has_ci: bool
    has_ship_script: bool
    validation_commands: list[str] = field(default_factory=list)
    delivery_profile: dict[str, Any] | None = None
    worktree_include_files: list[str] = field(default_factory=list)
    has_push_ci: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_git(cwd: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    return _run_git(repo_root, "show-ref", "--verify", "--quiet", ref).returncode == 0


def _resolve_default_branch(repo_root: Path) -> str:
    res = _run_git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if res.returncode == 0:
        ref = res.stdout.strip()
        if ref:
            return ref.removeprefix("origin/")

    for candidate in ("main", "master"):
        if _git_ref_exists(repo_root, f"refs/heads/{candidate}") or _git_ref_exists(
            repo_root, f"refs/remotes/origin/{candidate}"
        ):
            return candidate

    head_res = _run_git(repo_root, "symbolic-ref", "--short", "HEAD")
    if head_res.returncode == 0 and head_res.stdout.strip():
        return head_res.stdout.strip()

    return "main"


def _read_repo_docs(repo_root: Path) -> str:
    chunks: list[str] = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        doc = repo_root / name
        if doc.is_file():
            try:
                chunks.append(doc.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return "\n".join(chunks)


def _parse_flow_list_items(raw_items: str, triggers: set[str]) -> None:
    for item in raw_items.split(","):
        tok = item.strip().strip("'\"").lower()
        if tok:
            triggers.add(tok)


def _extract_workflow_triggers(workflow_path: Path) -> set[str]:
    try:
        text = workflow_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    triggers: set[str] = set()
    in_on = False
    in_flow_list = False
    trigger_indent: int | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        stripped = line.lstrip(" \t")
        if not stripped or stripped == "---":
            continue
        indent = len(line) - len(stripped)
        if in_flow_list:
            if "]" in stripped:
                before, _ = stripped.split("]", 1)
                _parse_flow_list_items(before, triggers)
                in_flow_list = False
            else:
                _parse_flow_list_items(stripped, triggers)
            continue
        if not in_on:
            if indent == 0:
                m = _ON_HEADER_RE.match(stripped)
                if m:
                    rest = m.group(1).strip()
                    if rest:
                        if rest.startswith("["):
                            inner = rest[1:]
                            if "]" in inner:
                                _parse_flow_list_items(inner.split("]", 1)[0], triggers)
                            else:
                                _parse_flow_list_items(inner, triggers)
                                in_flow_list = True
                        elif rest.startswith("{"):
                            depth = 0
                            buf: list[str] = []
                            for ch in rest[1:-1] if rest.endswith("}") else rest[1:]:
                                if ch in "{[":
                                    depth += 1
                                elif ch in "}]":
                                    depth = max(0, depth - 1)
                                elif ch == "," and depth == 0:
                                    key = "".join(buf).split(":", 1)[0].strip().strip("'\"").lower()
                                    if key:
                                        triggers.add(key)
                                    buf.clear()
                                    continue
                                buf.append(ch)
                            if buf:
                                key = "".join(buf).split(":", 1)[0].strip().strip("'\"").lower()
                                if key:
                                    triggers.add(key)
                        else:
                            tok = rest.strip("'\"").lower()
                            if tok:
                                triggers.add(tok)
                    else:
                        in_on = True
                        trigger_indent = None
            continue
        if indent == 0 and not stripped.startswith("-"):
            in_on = False
            continue
        if trigger_indent is None:
            trigger_indent = indent
        if indent != trigger_indent:
            continue
        if stripped.startswith("["):
            inner = stripped[1:]
            if "]" in inner:
                _parse_flow_list_items(inner.split("]", 1)[0], triggers)
            else:
                _parse_flow_list_items(inner, triggers)
                in_flow_list = True
        elif stripped.startswith("-"):
            item = stripped[1:].strip()
            tok = item.split(":", 1)[0].strip().strip("'\"").lower()
            if tok:
                triggers.add(tok)
        elif ":" in stripped:
            key = stripped.split(":", 1)[0].strip().strip("'\"").lower()
            if key:
                triggers.add(key)
        else:
            tok = stripped.strip("'\"").lower()
            if tok:
                triggers.add(tok)
    return triggers


def _workflow_triggers_pr(workflow_path: Path) -> bool:
    return bool(_extract_workflow_triggers(workflow_path) & {"pull_request", "pull_request_target"})


def _workflow_triggers_push(workflow_path: Path) -> bool:
    return "push" in _extract_workflow_triggers(workflow_path)


def _inspect_workflows(repo_root: Path) -> tuple[bool, bool, bool]:
    has_ci = False
    has_pr_ci = False
    has_push_ci = False
    for rel_dir in (".forgejo/workflows", ".github/workflows"):
        wf_dir = repo_root / rel_dir
        if not wf_dir.is_dir():
            continue
        try:
            for entry in wf_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() in {".yml", ".yaml"}:
                    has_ci = True
                    triggers = _extract_workflow_triggers(entry)
                    if triggers & {"pull_request", "pull_request_target"}:
                        has_pr_ci = True
                    if "push" in triggers:
                        has_push_ci = True
        except OSError:
            continue
    return has_ci, has_pr_ci, has_push_ci


def _has_workflow_files(repo_root: Path) -> bool:
    return _inspect_workflows(repo_root)[0]


def _read_validation_manifest(repo_root: Path) -> list[str]:
    manifest_path = repo_root / ".factory" / "validation.json"
    if not manifest_path.is_file():
        return []
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    cmds = doc.get("validation_commands")
    if not isinstance(cmds, list) or not cmds:
        return []
    if not all(isinstance(c, str) and c.strip() for c in cmds):
        return []
    return [c.strip() for c in cmds]


def _detects_pytest(repo_root: Path) -> bool:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if _PYTEST_SECTION_RE.search(text):
            return True
    tests_dir = repo_root / "tests"
    if tests_dir.is_dir():
        try:
            if any(tests_dir.glob("test_*.py")):
                return True
        except OSError:
            pass
    return False


def _detect_validation_commands(repo_root: Path) -> list[str]:
    commands: list[str] = []
    has_validate_script = (repo_root / "validate.py").is_file()
    if has_validate_script:
        commands.append("python3 validate.py")
    if (repo_root / "tests" / "__init__.py").is_file():
        commands.append("python3 -m unittest")
    if not has_validate_script:
        if _detects_pytest(repo_root):
            if (repo_root / "uv.lock").is_file():
                commands.append("uv run pytest -q")
            else:
                commands.append("python3 -m pytest")
        tests_dir = repo_root / "tests"
        mjs_files: list[Path] = []
        if tests_dir.is_dir():
            try:
                mjs_files = sorted(p for p in tests_dir.glob("test_*.mjs") if p.is_file())
            except OSError:
                mjs_files = []
        if mjs_files:
            rel_paths = " ".join(p.relative_to(repo_root).as_posix() for p in mjs_files)
            commands.append(f"node --test {rel_paths}")
    return commands


def _parse_worktree_include(repo_root: Path) -> list[str]:
    include_file = repo_root / ".worktreeinclude"
    if not include_file.is_file():
        return []
    try:
        lines = include_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    patterns: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.append(stripped)
    return patterns


def _extract_repo_slug(remote_url: str) -> str | None:
    url = remote_url.strip()
    if not url:
        return None
    if "://" in url:
        parsed = urlparse(url)
        if not parsed.netloc:
            return None
        path = parsed.path.lstrip("/")
    elif ":" in url and not url.startswith("/"):
        _, _, path = url.partition(":")
        path = path.lstrip("/")
    else:
        return None

    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2:
        return None
    return f"{parts[-2]}/{parts[-1]}"


def _find_pi_team_run() -> str | None:
    found = shutil.which("pi-team-run")
    if found:
        return found
    candidate = Path.home() / ".pi" / "agent" / "bin" / "pi-team-run"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _fetch_delivery_profile(repo_root: Path) -> dict[str, Any] | None:
    binary = _find_pi_team_run()
    if not binary:
        return None
    remote_res = _run_git(repo_root, "remote", "get-url", "origin")
    if remote_res.returncode != 0:
        return None
    slug = _extract_repo_slug(remote_res.stdout)
    if not slug:
        return None
    try:
        res = subprocess.run(
            [binary, "delivery-profile", slug, "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def resolve_repo_policy(repo_path: str | Path) -> RepoPolicy:
    """Inspect a git repository and return its resolved RepoPolicy."""
    path = Path(repo_path)
    if not path.exists():
        raise ValueError(f"Not a git repository: {repo_path}")
    cwd = path if path.is_dir() else path.parent

    top_res = _run_git(cwd, "rev-parse", "--show-toplevel")
    if top_res.returncode != 0 or not top_res.stdout.strip():
        raise ValueError(f"Not a git repository: {repo_path}")

    repo_root_path = Path(top_res.stdout.strip()).resolve()
    common_res = _run_git(repo_root_path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    canonical_name = repo_root_path.name
    if common_res.returncode == 0 and common_res.stdout.strip():
        common_path = Path(common_res.stdout.strip()).resolve()
        if common_path.name == ".git" and common_path.parent.name:
            canonical_name = common_path.parent.name
    docs_text = _read_repo_docs(repo_root_path)
    has_ship_script = (repo_root_path / "scripts" / "ship.sh").is_file()
    has_ci, has_pr_ci, has_push_ci = _inspect_workflows(repo_root_path)
    explicit_no_ci = bool(_NO_CI_RE.search(docs_text))
    explicit_ship_doc = bool(_SHIP_DOC_RE.search(docs_text))

    if has_ship_script or explicit_ship_doc:
        delivery_style = "server_pr_ship"
    elif has_pr_ci and not explicit_no_ci:
        delivery_style = "pr_ci"
    elif explicit_no_ci:
        delivery_style = "local_squash_no_ci"
    else:
        delivery_style = "local_squash"

    return RepoPolicy(
        repo_root=str(repo_root_path),
        repo_name=canonical_name,
        default_branch=_resolve_default_branch(repo_root_path),
        delivery_style=delivery_style,
        has_ci=has_ci,
        has_ship_script=has_ship_script,
        validation_commands=_read_validation_manifest(repo_root_path) or _detect_validation_commands(repo_root_path),
        delivery_profile=_fetch_delivery_profile(repo_root_path),
        worktree_include_files=_parse_worktree_include(repo_root_path),
        has_push_ci=has_push_ci,
    )


def _is_safe_relative_pattern(pattern: str) -> bool:
    if not pattern or pattern.startswith("#") or pattern.startswith("/"):
        return False
    p = Path(pattern)
    if p.is_absolute() or ".." in p.parts:
        return False
    return True


def _is_safe_inside_root(root: Path, target: Path, *, check_target_resolve: bool = True) -> bool:
    try:
        rel = target.relative_to(root)
    except ValueError:
        return False
    if rel.is_absolute() or ".." in rel.parts:
        return False
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            try:
                if not cur.resolve().is_relative_to(root):
                    return False
            except OSError:
                return False
    if check_target_resolve:
        try:
            return target.resolve().is_relative_to(root)
        except OSError:
            return False
    return True


def _tracked_paths(repo_dir: Path) -> set[str]:
    res = _run_git(repo_dir, "ls-files", "-z")
    if res.returncode != 0 or not res.stdout:
        return set()
    return {entry for entry in res.stdout.split("\0") if entry}


def _filter_gitignored(source_repo: Path, rel_paths: list[str]) -> set[str]:
    if not rel_paths:
        return set()
    payload = "\0".join(rel_paths) + "\0"
    res = _run_git(source_repo, "check-ignore", "-z", "--stdin", input_text=payload)
    if res.returncode not in (0, 1) or not res.stdout:
        return set()
    return {entry for entry in res.stdout.split("\0") if entry}


def copy_worktree_includes(
    source_repo: Path,
    worktree_path: Path,
    patterns: list[str],
) -> list[str]:
    """Copy existing gitignored files matching patterns from source_repo to worktree_path."""
    src_root = Path(source_repo).resolve()
    dst_root = Path(worktree_path).resolve()
    if not src_root.is_dir() or not dst_root.is_dir() or not patterns:
        return []

    tracked = _tracked_paths(src_root) | _tracked_paths(dst_root)
    candidates: dict[str, Path] = {}

    for raw_pattern in patterns:
        pattern = raw_pattern.strip()
        if not _is_safe_relative_pattern(pattern):
            continue
        if pattern == "**":
            matches = src_root.rglob("*")
        elif pattern.startswith("**/"):
            remainder = pattern[3:]
            matches = src_root.rglob(remainder) if remainder else src_root.rglob("*")
        else:
            matches = src_root.glob(pattern)
        for match in sorted(matches):
            if not _is_safe_inside_root(src_root, match):
                continue
            if not match.is_file():
                continue
            rel_posix = match.relative_to(src_root).as_posix()
            if rel_posix in tracked:
                continue
            candidates.setdefault(rel_posix, match)

    if not candidates:
        return []

    ignored = _filter_gitignored(src_root, list(candidates.keys()))
    if not ignored:
        return []

    copied: list[str] = []
    for rel_posix, src_file in candidates.items():
        if rel_posix not in ignored:
            continue
        dst_file = dst_root / rel_posix
        if not _is_safe_inside_root(dst_root, dst_file, check_target_resolve=False):
            continue
        if dst_file.exists() and dst_file.is_dir():
            continue
        if dst_file.is_symlink():
            try:
                if not dst_file.resolve().is_relative_to(dst_root):
                    continue
            except OSError:
                continue
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied.append(rel_posix)

    return copied


def effective_delivery_mode(policy: RepoPolicy, requested_mode: str) -> str:
    """Resolve the effective delivery mode from a requested mode and RepoPolicy."""
    if requested_mode not in VALID_REQUESTED_MODES:
        raise ValueError(
            f"Unknown delivery mode {requested_mode!r}; expected one of {', '.join(VALID_REQUESTED_MODES)}"
        )
    if requested_mode in ("auto", "deliver"):
        return "deliver"
    return requested_mode
