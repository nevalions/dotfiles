"""Artifact helpers for <worktree>/.factory/ file-by-reference handoffs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .jev_questions import agy_model_args, model_effort_for, read_secure_env_key
from .ssh_mux import (
    DEFAULT_GIT_RETRY_ATTEMPTS,
    DEFAULT_GIT_RETRY_BACKOFF_S,
    run_git_with_transient_retry,
)
from .telemetry import parse_agy_stream_json

FACTORY_DIR_NAME = ".factory"
VERDICT_RE = re.compile(
    r"^[ \t]*(?:(?:[-*]|#{1,6})[ \t]+)?[*_`]*VERDICT[*_]*[ \t]*:[ \t*_`]*(?:VERDICT[ \t]*:[ \t*_`]*)?\b(PASS|FIX|BLOCKED)\b",
    re.IGNORECASE | re.MULTILINE,
)
CLEANUP_VERDICT_RE = re.compile(
    r"^[ \t]*(?:(?:[-*]|#{1,6})[ \t]+)?[*_`]*CLEANUP_VERDICT[*_]*[ \t]*:[ \t*_`]*(?:CLEANUP_VERDICT[ \t]*:[ \t*_`]*)?\b(APPROVE|HOLD)\b",
    re.IGNORECASE | re.MULTILINE,
)
CLEANUP_AUDIT_NETWORK_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
)
_HEADLESS_AGY_STRIP_ENV_KEYS: tuple[str, ...] = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_CURRENT_DESKTOP",
    "DESKTOP_SESSION",
    "KDE_FULL_SESSION",
    "GNOME_DESKTOP_SESSION_ID",
)
_HEADLESS_AGY_BROWSER = "/bin/false"
SHA_RE = re.compile(r"\b([0-9a-f]{64})\b", re.IGNORECASE)
FINDING_KEY_RE = re.compile(r"\[(KEY-[A-Za-z0-9_-]+)\]")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*$")
_REQ_DEFECTS_ATX_RE = re.compile(
    r"^\s{0,3}(#{1,6})\s+(?:\*\*)?Required\s+Defects(?:\s*:)?(?:\*\*)?(?:\s*\([^)]*\))?\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_HONCHO_FAILURE_RE = re.compile(
    r"(?:"
    r"\bhoncho_api_key\b"
    r"|\bnot configured\b"
    r"|\bunavailable\b"
    r"|\bunsaved\b"
    r"|\brbw locked\b"
    r"|\bmcp tools? (?:not|were not|are not|unavailable)\b"
    r"|\bno (?:native )?honcho\b"
    r"|\bnot (?:attached|loaded|bound|exposed|available|present|mounted)\b"
    r"|\b(?:connection|http|network|auth|permission) (?:error|failed|denied|timeout|refused)\b"
    r"|^(?:failed|error|blocked|denied)\b"
    r"|^skipped\b.*(?:\bkey\b|\bmcp\b|\bconfigured\b|\bunavailable\b|\battached\b|\bloaded\b|\bbound\b|\bexposed\b|\bmounted\b|\bmissing\b|\blocked\b|\berror\b|\bfailed\b)"
    r")",
    re.IGNORECASE,
)
_REQ_DEFECTS_LABEL_RE = re.compile(
    r"^(?:[-*]\s+)?(?:\*\*Required\s+Defects(?:\s*\([^)]*\))?(?:\s*:)?\*\*\s*:?|Required\s+Defects(?:\s*\([^)]*\))?\s*:)\s*(.*)$",
    re.IGNORECASE,
)
_SIBLING_ALWAYS_NAMES = (
    r"Advisory(?:\s+Notes?)?"
    r"|Verification(?:\s+Summary)?"
    r"|Non[- ]Blocking(?:\s+Notes?)?"
    r"|Resolved(?:\s+(?:Defects?|Findings?|Issues?))?"
    r"|Previously\s+Resolved"
    r"|Follow[- ]?ups?"
)
_SIBLING_LABEL_ONLY_NAMES = rf"(?:{_SIBLING_ALWAYS_NAMES}|Summary|Checks(?:\s+Summary)?)"


def _compile_sibling_header_re(names: str) -> re.Pattern[str]:
    return re.compile(
        rf"^(?:[-*]\s+)?(?:\*\*(?:{names})(?:\s*\([^)]*\))?(?:\s*:)?\*\*\s*:?(?:\s|$)|(?:{names})(?:\s*\([^)]*\))?\s*:)",
        re.IGNORECASE,
    )


_SIBLING_ALWAYS_RE = _compile_sibling_header_re(_SIBLING_ALWAYS_NAMES)
_SIBLING_LABEL_ONLY_RE = _compile_sibling_header_re(_SIBLING_LABEL_ONLY_NAMES)
_NON_FAST_FORWARD_RE = re.compile(r"non-fast-forward", re.IGNORECASE)


def factory_dir(worktree: str | Path) -> Path:
    path = Path(worktree) / FACTORY_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
        os.replace(str(tmp_path), str(path))
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(worktree),
        capture_output=True,
        text=True,
        check=False,
    )


_FORCE_WITH_LEASE_PREFIXES: tuple[str, ...] = ("factory/", "portfolio-sync/")


def validate_feature_branch_name(branch: str, *, base_branch: str = "main") -> str:
    name = str(branch or "").strip()
    if not name:
        raise ValueError("Feature branch name must not be empty.")
    protected = {b for b in (str(base_branch or "").strip(), "main", "master") if b}
    if name in protected:
        raise ValueError(f"Refusing protected branch name {name!r}.")
    if name.startswith("-") or name.startswith("/") or name.endswith("/") or name.startswith(".") or name.endswith("."):
        raise ValueError(f"Invalid feature branch name {name!r}.")
    if name.endswith(".lock") or "//" in name or ".." in name or ":" in name or "@{" in name:
        raise ValueError(f"Invalid feature branch name {name!r}.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch in "~^?*[]\\" for ch in name):
        raise ValueError(f"Invalid feature branch name {name!r}.")
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        raise ValueError(f"Invalid feature branch name {name!r}.")
    return name


def _can_force_with_lease_branch(lane_branch: str, *, base_branch: str) -> bool:
    try:
        name = validate_feature_branch_name(lane_branch, base_branch=base_branch)
    except ValueError:
        return False
    return any(name.startswith(prefix) and len(name) > len(prefix) for prefix in _FORCE_WITH_LEASE_PREFIXES)


def _is_non_fast_forward_push_error(output: str) -> bool:
    return bool(_NON_FAST_FORWARD_RE.search(output or ""))


def push_feature_branch(
    wt: Path,
    *,
    remote: str,
    lane_branch: str,
    base_branch: str,
    allow_force_with_lease: bool = False,
    push_ref: str | None = None,
    log_fn: Callable[[str], None] | None = None,
    retry_attempts: int = DEFAULT_GIT_RETRY_ATTEMPTS,
    retry_backoff_s: float = DEFAULT_GIT_RETRY_BACKOFF_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Push a feature branch, retrying with --force-with-lease only for guarded factory/* or portfolio-sync/* NFF rejections.

    Returns True when --force-with-lease was used, False when plain push succeeded.
    """
    if push_ref is None:
        push_args = ("push", "-u", remote, lane_branch)
        lease_args = ("push", "--force-with-lease", "-u", remote, lane_branch)
    else:
        push_args = ("push", remote, push_ref)
        lease_args = ("push", "--force-with-lease", remote, push_ref)
    push_proc = run_git_with_transient_retry(
        lambda: _git(wt, *push_args),
        attempts=retry_attempts,
        backoff_s=retry_backoff_s,
        sleep_fn=sleep_fn,
    )
    if push_proc.returncode == 0:
        return False
    combined = f"{push_proc.stderr}\n{push_proc.stdout}"
    if (
        allow_force_with_lease
        and _can_force_with_lease_branch(lane_branch, base_branch=base_branch)
        and _is_non_fast_forward_push_error(combined)
    ):
        if log_fn is not None:
            log_fn(
                f"Plain push to {remote}/{lane_branch} rejected non-fast-forward; "
                "retrying with --force-with-lease."
            )
        lease_proc = run_git_with_transient_retry(
            lambda: _git(wt, *lease_args),
            attempts=retry_attempts,
            backoff_s=retry_backoff_s,
            sleep_fn=sleep_fn,
        )
        if lease_proc.returncode != 0:
            raise RuntimeError(
                f"git push --force-with-lease failed: {lease_proc.stderr.strip() or lease_proc.stdout.strip()}"
            )
        return True
    raise RuntimeError(f"git push failed: {push_proc.stderr.strip() or push_proc.stdout.strip()}")


def _resolve_commit(worktree: Path, ref: str) -> str | None:
    raw = str(ref or "").strip()
    if not raw or raw.startswith("-"):
        return None
    proc = _git(worktree, "rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}")
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip().lower()
    if len(sha) != 40 or not all(ch in "0123456789abcdef" for ch in sha):
        return None
    return sha


def _is_ancestor(worktree: Path, ancestor: str, descendant: str) -> bool:
    return _git(worktree, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def resolve_and_validate_base_sha(
    worktree: str | Path,
    candidate_base_sha: str,
    *,
    current_base_sha: str | None = None,
    base_branch: str | None = None,
    base_ref: str | None = None,
    allow_refresh: bool = True,
) -> tuple[str, bool]:
    wt = Path(worktree)
    resolved = _resolve_commit(wt, candidate_base_sha)
    if resolved is None:
        raise ValueError(f"Invalid base_sha {candidate_base_sha!r}: does not resolve to a commit.")
    current_raw = str(current_base_sha or "").strip()
    if not current_raw:
        return resolved, False
    current_resolved = _resolve_commit(wt, current_raw)
    if current_resolved == resolved:
        return resolved, False
    if not allow_refresh:
        raise ValueError(
            f"Refusing base_sha refresh from {current_raw!r} to {resolved}: refresh disabled."
        )
    if not _is_ancestor(wt, resolved, "HEAD"):
        raise ValueError(
            f"Invalid base_sha {resolved}: commit is not an ancestor of HEAD."
        )
    if current_resolved is not None and _is_ancestor(wt, resolved, current_resolved):
        raise ValueError(
            f"Invalid base_sha {resolved}: strict downgrade behind current base_sha {current_resolved}."
        )
    target_branch = str(base_branch or "").strip() or "main"
    candidate_refs: list[str] = []
    for raw_ref in (
        str(base_ref or "").strip(),
        f"refs/remotes/origin/{target_branch}",
        f"refs/heads/{target_branch}",
    ):
        if raw_ref and raw_ref not in candidate_refs:
            candidate_refs.append(raw_ref)
    existing_refs = [ref for ref in candidate_refs if _resolve_commit(wt, ref) is not None]
    if not existing_refs:
        raise ValueError(
            f"Invalid base_sha {resolved}: no trusted base ref found among {candidate_refs}."
        )
    if not any(_is_ancestor(wt, resolved, ref) for ref in existing_refs):
        raise ValueError(
            f"Invalid base_sha {resolved}: commit is not reachable from any trusted base ref {existing_refs}."
        )
    return resolved, True


def freeze_candidate(
    worktree: str | Path,
    base_sha: str,
    *,
    checks: list[dict[str, Any]] | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """Freeze tracked + untracked candidate diff into .factory/diff.patch and compute exact SHA-256."""
    wt = Path(worktree)
    fdir = wt / FACTORY_DIR_NAME
    task = read_json(fdir / "task.json")
    task_base_sha = str(task.get("base_sha") or "").strip() if task is not None else ""
    task_base_branch = str(task.get("base_branch") or "").strip() or None if task is not None else None
    task_base_ref = str(task.get("base_ref") or "").strip() or None if task is not None else None
    resolved_base_sha, base_changed = resolve_and_validate_base_sha(
        wt,
        base_sha,
        current_base_sha=task_base_sha or None,
        base_branch=task_base_branch,
        base_ref=task_base_ref,
    )

    fdir = factory_dir(wt)
    status = _git(wt, "status", "--porcelain", "-uall")
    changed_paths: list[str] = []
    untracked_paths: list[str] = []
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel.startswith(f"{FACTORY_DIR_NAME}/") or rel == FACTORY_DIR_NAME:
            continue
        changed_paths.append(rel)
        if code == "??":
            untracked_paths.append(rel)

    diff_proc = _git(wt, "diff", "--no-color", resolved_base_sha, "--", ".", f":(exclude){FACTORY_DIR_NAME}")
    if diff_proc.returncode != 0:
        detail = diff_proc.stderr.strip() or diff_proc.stdout.strip() or f"exit {diff_proc.returncode}"
        raise RuntimeError(f"git diff failed for base_sha {resolved_base_sha}: {detail}")
    parts: list[str] = [diff_proc.stdout]
    for rel in sorted(untracked_paths):
        fpath = wt / rel
        if fpath.is_file() and not fpath.is_symlink():
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                content = "<unreadable>"
            parts.append(f"\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(content.splitlines())} @@\n")
            parts.extend(f"+{ln}\n" for ln in content.splitlines())

    patch_text = "".join(parts)
    patch_bytes = patch_text.encode("utf-8")
    digest = hashlib.sha256(patch_bytes).hexdigest()

    patch_path = fdir / "diff.patch"
    patch_path.write_bytes(patch_bytes)

    added = sum(1 for ln in patch_text.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in patch_text.splitlines() if ln.startswith("-") and not ln.startswith("---"))

    checks_list = checks or []
    checks_payload = {
        "candidate_sha256": digest,
        "checks": checks_list,
        "all_passed": bool(checks_list) and all(c.get("exit_code") == 0 for c in checks_list),
        "checks_missing": not checks_list,
    }
    write_json(fdir / "checks.json", checks_payload)

    existing = read_json(fdir / "candidate.json") or {}
    clean_summary = summary.strip() if isinstance(summary, str) and summary.strip() else existing.get("summary", "")
    candidate_payload = {
        "candidate_sha256": digest,
        "base_sha": resolved_base_sha,
        "files_changed": sorted(set(changed_paths)),
        "computed": {
            "files": len(set(changed_paths)),
            "added": added,
            "removed": removed,
        },
        "checks": checks if checks is not None else existing.get("checks", []),
        "summary": clean_summary,
    }
    write_json(fdir / "candidate.json", candidate_payload)
    if task is not None and (base_changed or (task_base_sha and task_base_sha != resolved_base_sha)):
        if task_base_sha and task_base_sha != resolved_base_sha:
            task.setdefault("initial_base_sha", task_base_sha)
        task["base_sha"] = resolved_base_sha
        write_json(fdir / "task.json", task)
    return candidate_payload


def clear_blocker(worktree: str | Path) -> dict[str, Any]:
    """Safely remove only <worktree>/.factory/blocker.json if it is a regular file."""
    wt = Path(worktree).resolve()
    blocker_path = wt / FACTORY_DIR_NAME / "blocker.json"
    if not blocker_path.exists() and not blocker_path.is_symlink():
        return {"removed": False, "path": str(blocker_path)}
    if blocker_path.is_symlink() or not blocker_path.is_file():
        raise RuntimeError(f"Refusing to remove non-regular blocker path: {blocker_path}")
    blocker_path.unlink()
    return {"removed": True, "path": str(blocker_path)}


def preflight_candidate(
    worktree: str | Path,
    *,
    expected_sha: str | None = None,
    base_branch: str | None = None,
    write_artifact: bool = True,
) -> dict[str, Any]:
    """Compute deterministic pre-review verification summary (.factory/preflight.json)."""
    wt = Path(worktree).resolve()
    fdir = wt / FACTORY_DIR_NAME
    diff_path = fdir / "diff.patch"
    diff_sha = hashlib.sha256(diff_path.read_bytes()).hexdigest() if diff_path.is_file() else None

    candidate = read_json(fdir / "candidate.json") or {}
    checks_doc = read_json(fdir / "checks.json") or {}
    task = read_json(fdir / "task.json") or {}

    cand_sha = candidate.get("candidate_sha256")
    checks_sha = checks_doc.get("candidate_sha256")
    checks_list = checks_doc.get("checks") if isinstance(checks_doc.get("checks"), list) else []
    failed_checks = [
        {"command": c.get("command"), "exit_code": c.get("exit_code")}
        for c in checks_list
        if isinstance(c, dict) and c.get("exit_code") != 0
    ]
    all_checks_passed = bool(checks_doc.get("all_passed")) and not failed_checks
    sha_consistent = bool(
        diff_sha
        and cand_sha == diff_sha
        and checks_sha == diff_sha
        and (expected_sha is None or expected_sha == diff_sha)
    )

    status_proc = _git(wt, "status", "--porcelain", "-uall")
    dirty_non_factory: list[str] = []
    for line in status_proc.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel == FACTORY_DIR_NAME or rel.startswith(f"{FACTORY_DIR_NAME}/"):
            continue
        dirty_non_factory.append(rel)

    head_proc = _git(wt, "rev-parse", "HEAD")
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    target_branch = base_branch or str(task.get("base_branch") or "main")
    merge_target: str | None = None
    for ref in (f"origin/{target_branch}", target_branch):
        if _git(wt, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
            merge_target = ref
            break
    merge_clean: bool | None = None
    if merge_target and head_sha:
        mt = _git(wt, "merge-tree", "--write-tree", merge_target, head_sha)
        if mt.returncode == 0:
            merge_clean = True
        elif mt.returncode == 1:
            merge_clean = False

    has_blocker = (fdir / "blocker.json").is_file()
    payload: dict[str, Any] = {
        "worktree": str(wt),
        "head_sha": head_sha,
        "base_sha": candidate.get("base_sha") or task.get("base_sha"),
        "diff_sha256": diff_sha,
        "candidate_sha256": cand_sha,
        "checks_sha256": checks_sha,
        "expected_sha256": expected_sha,
        "sha_consistent": sha_consistent,
        "checks_count": len(checks_list),
        "checks_missing": not checks_list,
        "all_checks_passed": all_checks_passed,
        "failed_checks": failed_checks,
        "files_changed": list(candidate.get("files_changed") or []),
        "computed": dict(candidate.get("computed") or {}),
        "dirty_non_factory": sorted(set(dirty_non_factory)),
        "merge_target": merge_target,
        "merge_clean": merge_clean,
        "has_blocker": has_blocker,
        "ready_for_review": bool(sha_consistent and all_checks_passed and checks_list and not has_blocker),
    }
    if write_artifact:
        write_json(factory_dir(wt) / "preflight.json", payload)
    return payload


@dataclass(frozen=True)
class ReviewVerdict:
    verdict: str
    candidate_sha256: str | None
    finding_keys: tuple[str, ...]
    raw_text: str


def _extract_required_defects_section(text: str) -> str | None:
    found = False
    in_section = False
    section_level: int | None = None
    fence_char: str | None = None
    fence_len = 0
    collected: list[str] = []

    for line in text.splitlines():
        if fence_char is not None:
            m_close = _FENCE_RE.match(line)
            if (
                m_close
                and m_close.group(1)[0] == fence_char
                and len(m_close.group(1)) >= fence_len
                and not m_close.group(2).strip()
            ):
                fence_char = None
                fence_len = 0
            if in_section:
                collected.append(line)
            continue

        m_fence = _FENCE_RE.match(line)
        if m_fence:
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            if in_section:
                collected.append(line)
            continue

        m_req_atx = _REQ_DEFECTS_ATX_RE.match(line)
        if m_req_atx:
            found = True
            in_section = True
            section_level = len(m_req_atx.group(1))
            if m_req_atx.group(2):
                collected.append(m_req_atx.group(2))
            continue

        m_req_label = _REQ_DEFECTS_LABEL_RE.match(line)
        if m_req_label:
            found = True
            in_section = True
            section_level = None
            if m_req_label.group(1):
                collected.append(m_req_label.group(1))
            continue

        if not in_section:
            continue

        m_atx = _ATX_HEADING_RE.match(line)
        if m_atx:
            if section_level is None or len(m_atx.group(1)) <= section_level:
                in_section = False
                continue
            collected.append(line)
            continue

        sibling_re = _SIBLING_LABEL_ONLY_RE if section_level is None else _SIBLING_ALWAYS_RE
        if sibling_re.match(line):
            in_section = False
            continue

        collected.append(line)

    if not found:
        return None
    return "\n".join(collected)


def parse_review(worktree: str | Path) -> ReviewVerdict | None:
    review_path = Path(worktree) / FACTORY_DIR_NAME / "review.md"
    if not review_path.exists():
        return None
    text = review_path.read_text(encoding="utf-8", errors="replace")
    m = VERDICT_RE.search(text)
    if not m:
        return None
    verdict = m.group(1).upper()
    sha_match = SHA_RE.search(text)
    sha = sha_match.group(1).lower() if sha_match else None
    section = _extract_required_defects_section(text)
    target = text if section is None else section
    keys = tuple(dict.fromkeys(FINDING_KEY_RE.findall(target)))
    return ReviewVerdict(verdict=verdict, candidate_sha256=sha, finding_keys=keys, raw_text=text)


def _readonly_print_settings(wt: Path) -> str:
    return json.dumps(
        {
            "trustedWorkspaces": [str(wt)],
            "permissions": {
                "deny": ["write_file(*)", "command(*)"],
                "allow": [f"read_file({wt})"],
            },
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _decode_process_output(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def run_adversarial_review(
    worktree: str | Path,
    *,
    model: str = "gemini-4-neon-high",
    effort: str = "high",
    dry_run: bool = False,
) -> Path:
    """Run a cold stateless agy --print review and write .factory/adversarial.md."""
    wt = Path(worktree).resolve()
    fdir = factory_dir(wt)
    out_path = fdir / "adversarial.md"
    usage_path = fdir / "adversarial.usage.json"
    if dry_run:
        out_path.write_text(
            "# Adversarial Review (dry-run)\n\nNo defects simulated in dry-run mode.\n",
            encoding="utf-8",
        )
        return out_path
    usage_path.unlink(missing_ok=True)
    prompt = (
        "Cold adversarial review ONLY. Do NOT edit files or run shell commands. "
        "Read .factory/task.json, .factory/plan.md, .factory/diff.patch, and .factory/checks.json using read_file. "
        "Report ONLY concrete high/medium defects keyed [KEY-N] with file:line and failure scenario, "
        "or state 'NO BLOCKING DEFECTS FOUND'."
    )
    started = time.monotonic()
    timed_out = False
    error_message = ""
    try:
        proc = subprocess.run(
            [
                "agy",
                *agy_model_args(model, effort),
                "--no-server",
                "--settings",
                _readonly_print_settings(wt),
                "--disable-slash-commands",
                "--output-format",
                "stream-json",
                "--print",
                prompt,
            ],
            cwd=str(wt),
            env=_cleanup_audit_env(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        returncode = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        returncode = 124
        stdout = _decode_process_output(exc.stdout)
        stderr = _decode_process_output(exc.stderr)
    except FileNotFoundError as exc:
        returncode = 127
        stdout = ""
        stderr = ""
        error_message = f"Adversarial review failed: agy executable not found ({exc})."
    except OSError as exc:
        returncode = 126
        stdout = ""
        stderr = ""
        error_message = f"Adversarial review failed: could not run agy ({exc})."
    wall_elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
    parsed = parse_agy_stream_json(stdout.splitlines(), {})
    resolved_model = str(parsed.get("model") or "").strip()
    if not resolved_model or resolved_model == "unknown":
        resolved_model = model
    effective_text = (parsed.get("assistant_text") or "").strip() or stdout.strip()
    if timed_out:
        body = "Adversarial review timed out after 300s (returncode 124)."
        partial = effective_text or stderr.strip()[:500]
        if partial:
            body += f"\n\nPartial output:\n\n{partial}"
    elif error_message:
        body = error_message
    else:
        body = effective_text if returncode == 0 and effective_text else (
            f"Adversarial review command exited {returncode}: {stderr.strip()[:500]}"
        )
    usage_doc: dict[str, Any] = {
        "model": resolved_model,
        "requested_model": model,
        "effort": model_effort_for(model, default=effort),
        "conversation_id": str(parsed.get("conversation_id") or ""),
        "api_calls": int(parsed.get("api_calls") or (1 if parsed.get("usage") else 0)),
        "elapsed_ms": parsed.get("elapsed_ms") if isinstance(parsed.get("elapsed_ms"), int) else wall_elapsed_ms,
        "tool_calls": int(parsed.get("tool_calls") or 0),
        "returncode": returncode,
        "usage": parsed.get("usage"),
        "timed_out": timed_out,
    }
    if error_message:
        usage_doc["error"] = error_message
    write_json(usage_path, usage_doc)
    out_path.write_text(f"# Cold Adversarial Review ({model})\n\n{body}\n", encoding="utf-8")
    return out_path


def parse_cleanup_verdict(text: str) -> str:
    m = CLEANUP_VERDICT_RE.search(text or "")
    return m.group(1).upper() if m else "HOLD"


def _load_agy_proxy_module() -> Any | None:
    resolved_parents = Path(__file__).resolve().parents
    candidates = [Path.home() / ".gemini" / "antigravity-cli" / "agy_proxy.py"]
    if len(resolved_parents) > 4:
        candidates.append(resolved_parents[4] / "agy" / ".gemini" / "antigravity-cli" / "agy_proxy.py")
    for candidate in candidates:
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location("_dotfiles_agy_proxy", candidate)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return None


def apply_agy_proxy_env(
    env: Mapping[str, str],
    *,
    zshrc_local_path: Path | None = None,
) -> dict[str, str]:
    """Backfill AGY proxy and NO_PROXY defaults when no proxy URL is already configured."""
    out = dict(env)
    mod = _load_agy_proxy_module()
    if mod is None:
        return out
    return mod.build_agy_proxy_env(out, force=False, zshrc_local_path=zshrc_local_path)


def prepare_isolated_agy_home(iso_home: Path, *, real_home: Path | None = None) -> None:
    """Create an isolated HOME linking only AGY auth/state (no global rules/plugins).

    Links ``~/.gemini/antigravity-cli``, ``~/.gemini/antigravity-unified-session``,
    and ``~/.config/antigravity/credential-user-scope`` (inside a real
    ``iso_home/.config/antigravity`` dir so ``plugin-secrets.json`` stays isolated).
    Omitting ``~/.gemini/config`` prevents global user rules/plugins from hijacking
    headless runs; callers needing custom hooks may write into ``iso_home/.gemini/config``.
    """
    base_home = Path.home() if real_home is None else real_home
    iso_gemini = iso_home / ".gemini"
    iso_gemini.mkdir(parents=True, exist_ok=True)
    if os.path.realpath(iso_home) == os.path.realpath(base_home):
        return

    real_agy_cli = base_home / ".gemini" / "antigravity-cli"
    iso_agy_cli = iso_gemini / "antigravity-cli"
    if real_agy_cli.is_dir() and not iso_agy_cli.exists() and not iso_agy_cli.is_symlink():
        try:
            os.symlink(real_agy_cli, iso_agy_cli)
        except OSError:
            pass

    real_unified = base_home / ".gemini" / "antigravity-unified-session"
    iso_unified = iso_gemini / "antigravity-unified-session"
    if real_unified.is_file() and not iso_unified.exists() and not iso_unified.is_symlink():
        try:
            os.symlink(real_unified, iso_unified)
        except OSError:
            pass

    real_scope = base_home / ".config" / "antigravity" / "credential-user-scope"
    if real_scope.is_file():
        iso_cfg_dir = iso_home / ".config" / "antigravity"
        iso_cfg_dir.mkdir(parents=True, exist_ok=True)
        iso_scope = iso_cfg_dir / "credential-user-scope"
        if not iso_scope.exists() and not iso_scope.is_symlink():
            try:
                os.symlink(real_scope, iso_scope)
            except OSError:
                pass


def build_headless_agy_env(
    env: Mapping[str, str] | None = None,
    *,
    env_path: Path | None = None,
    apply_proxy: bool = True,
    backfill_secure_env: bool = False,
    home_dir: Path | None = None,
    zshrc_local_path: Path | None = None,
    proxy_fn: Callable[..., dict[str, str]] | None = None,
) -> dict[str, str]:
    """Build a headless AGY subprocess env that cannot auto-spawn a GUI browser.

    Strips ``ANTIGRAVITY_*`` and desktop/display launcher vars, sets
    ``BROWSER=/bin/false`` so ``xdg-open`` fails fast instead of launching
    Firefox/Chromium when auth is missing, and optionally backfills proxy/CA env.
    """
    out = dict(os.environ if env is None else env)
    if backfill_secure_env:
        for key in CLEANUP_AUDIT_NETWORK_ENV_KEYS:
            if str(out.get(key) or "").strip():
                continue
            val = read_secure_env_key(key, env_path=env_path)
            if val:
                out[key] = val
    for key in list(out):
        if key.startswith("ANTIGRAVITY_"):
            out.pop(key, None)
    if apply_proxy:
        fn = proxy_fn or apply_agy_proxy_env
        out = dict(fn(out, zshrc_local_path=zshrc_local_path))
        for key in list(out):
            if key.startswith("ANTIGRAVITY_"):
                out.pop(key, None)
    for key in _HEADLESS_AGY_STRIP_ENV_KEYS:
        out.pop(key, None)
    out["BROWSER"] = _HEADLESS_AGY_BROWSER
    if home_dir is not None:
        out["HOME"] = str(home_dir)
    return out


def _cleanup_audit_env(*, env_path: Path | None = None) -> dict[str, str]:
    """Build subprocess env for cleanup audit, backfilling proxy/CA vars from 0600 .env."""
    return build_headless_agy_env(
        os.environ,
        env_path=env_path,
        apply_proxy=True,
        backfill_secure_env=True,
    )


def _run_cleanup_audit_flash(
    summary: Mapping[str, Any],
    *,
    flash_router: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Attempt stateless cleanup safety audit via FlashRouter before falling back to agy."""
    compact = json.dumps(dict(summary), ensure_ascii=False, sort_keys=True)
    system_prompt = (
        "Cold stateless worktree cleanup safety audit ONLY. "
        "Decide strictly from the verified Facts JSON whether this completed factory worktree "
        "and task branch are 100% safe to delete without losing unpushed work, unclosed Beads, "
        "or incomplete closeout. Respond ONLY with a JSON object containing keys: "
        "'verdict' ('APPROVE' or 'HOLD') and 'reason' (concise 1-line reason)."
    )
    lane_id = str(summary.get("lane_id") or "")
    try:
        res = flash_router.chat_json(
            system_prompt=system_prompt,
            user_prompt=compact,
            session_prefix="factory-cleanup-audit",
            temperature=0.0,
            role="cleanup",
            scope="cold_audit",
            lane_id=lane_id,
        )
    except Exception as exc:
        return None, {
            "attempted": True,
            "ok": False,
            "verdict": "HOLD",
            "reason": f"flash_error:{type(exc).__name__}",
            "error": str(exc),
        }

    parsed = res.parsed if isinstance(getattr(res, "parsed", None), Mapping) else {}
    verdict = str(parsed.get("verdict") or "HOLD").strip().upper()
    if verdict not in ("APPROVE", "HOLD"):
        verdict = "HOLD"
    reason = str(parsed.get("reason") or getattr(res, "error", "") or "flash_cleanup_hold").strip()[:200]
    attempts = list(getattr(res, "attempts", ()) or ())
    meta = {
        "attempted": True,
        "ok": bool(getattr(res, "ok", False)),
        "provider": str(getattr(res, "provider", "") or ""),
        "model": str(getattr(res, "model", "") or ""),
        "verdict": verdict,
        "reason": reason,
        "error": str(getattr(res, "error", "") or ""),
        "attempts": attempts,
    }
    if not getattr(res, "ok", False) or verdict != "APPROVE":
        return None, meta

    provider = str(getattr(res, "provider", "") or "")
    resp_model = str(getattr(res, "model", "") or "deepseek-v4.1-flash")
    full_model = f"{provider}/{resp_model}" if provider and "/" not in resp_model else resp_model
    runtime = str(getattr(res, "runtime", "") or "opencode_go")
    usage = getattr(res, "usage", None)
    session_id = str(getattr(res, "session_id", "") or "")
    usage_recorded = getattr(res, "usage_row", None) is not None
    raw_text = f"CLEANUP_VERDICT: APPROVE\nREASON: {reason}"
    return (
        {
            "model": full_model,
            "runtime": runtime,
            "verdict": "APPROVE",
            "reason": reason,
            "raw": raw_text[:1000],
            "transient": False,
            "usage": usage,
            "api_calls": 1,
            "conversation_id": session_id,
            "usage_recorded": usage_recorded,
            "flash_attempts": attempts,
        },
        meta,
    )


def run_cleanup_audit(
    worktree: str | Path,
    *,
    summary: Mapping[str, Any],
    model: str = "gemini-helium-xhigh",
    effort: str = "xhigh",
    dry_run: bool = False,
    dry_run_verdict: str = "APPROVE",
    flash_router: Any | None = None,
    use_flash: bool = False,
) -> dict[str, Any]:
    """Run a cold stateless cleanup safety audit (FlashRouter first when configured, agy fallback)."""
    wt = Path(worktree).resolve()
    if dry_run:
        verdict = "APPROVE" if str(dry_run_verdict).upper() == "APPROVE" else "HOLD"
        return {
            "model": model,
            "verdict": verdict,
            "reason": "dry_run_simulated",
            "raw": f"CLEANUP_VERDICT: {verdict}",
            "transient": False,
            "usage": None,
            "api_calls": 0,
            "conversation_id": "",
        }
    flash_meta: dict[str, Any] | None = None
    router = flash_router
    if router is None and use_flash:
        from .llm_router import FlashRouter

        router = FlashRouter()
    if router is not None:
        flash_audit, flash_meta = _run_cleanup_audit_flash(summary, flash_router=router)
        if flash_audit is not None:
            return flash_audit
    compact = json.dumps(dict(summary), ensure_ascii=False, sort_keys=True)
    prompt = (
        "Cold stateless worktree cleanup safety audit ONLY. Do NOT call any tools or run any shell commands; "
        "decide strictly from the verified Facts JSON below whether this completed factory worktree and task branch "
        "are 100% safe to delete without losing unpushed work, unclosed Beads, or incomplete closeout. "
        f"Facts: {compact}\n"
        "Respond with exactly two lines:\n"
        "CLEANUP_VERDICT: APPROVE | HOLD\n"
        "REASON: <concise 1-line reason>"
    )
    try:
        proc = subprocess.run(
            [
                "agy",
                *agy_model_args(model, effort),
                "--no-server",
                "--settings",
                _readonly_print_settings(wt),
                "--disable-slash-commands",
                "--output-format",
                "stream-json",
                "--print",
                prompt,
            ],
            cwd=str(wt),
            env=_cleanup_audit_env(),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired:
        out = {
            "model": model,
            "verdict": "HOLD",
            "reason": "agy cleanup audit timed out after 180s",
            "raw": "",
            "transient": True,
            "usage": None,
            "api_calls": 0,
            "conversation_id": "",
        }
        if flash_meta is not None:
            out["flash_fallback"] = flash_meta
        return out
    except OSError as exc:
        out = {
            "model": model,
            "verdict": "HOLD",
            "reason": f"agy cleanup audit spawn failed: {exc}",
            "raw": "",
            "transient": True,
            "usage": None,
            "api_calls": 0,
            "conversation_id": "",
        }
        if flash_meta is not None:
            out["flash_fallback"] = flash_meta
        return out
    parsed = parse_agy_stream_json((proc.stdout or "").splitlines(), {})
    resolved_model = str(parsed.get("model") or "").strip()
    if not resolved_model or resolved_model == "unknown":
        resolved_model = model
    stdout = (parsed.get("assistant_text") or "").strip() or (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    raw = stdout if proc.returncode == 0 and stdout else (stderr[:400] if stderr else "")
    verdict = parse_cleanup_verdict(stdout) if (proc.returncode == 0 and stdout) else "HOLD"
    reason = ""
    for line in stdout.splitlines():
        if line.strip().upper().startswith("REASON:"):
            reason = line.split(":", 1)[1].strip()
            break
    if not reason:
        if stdout:
            reason = stdout.splitlines()[-1][:200]
        elif stderr:
            reason = f"agy exit {proc.returncode}: {stderr.splitlines()[-1][:180]}"
        else:
            reason = f"agy exit {proc.returncode} (empty stdout)"
    out = {
        "model": resolved_model,
        "verdict": verdict,
        "reason": reason,
        "raw": raw[:1000],
        "transient": bool(proc.returncode != 0 or not stdout),
        "usage": parsed.get("usage"),
        "api_calls": int(parsed.get("api_calls") or (1 if parsed.get("usage") else 0)),
        "conversation_id": str(parsed.get("conversation_id") or ""),
    }
    if flash_meta is not None:
        out["flash_fallback"] = flash_meta
    return out


def _is_wiki_repo(wt: Path, remote: str) -> bool:
    url = _git(wt, "remote", "get-url", remote).stdout.strip().lower()
    return "linroot-wiki-code" in url


def _deliver_wiki_push(
    wt: Path,
    *,
    ledger: Any | None,
    lane_id: str | None,
    remote: str,
    base_branch: str,
    cleanup: bool,
) -> dict[str, Any]:
    """Verify wiki lock + RW-only diff + clean tree, then non-force push to linroot-wiki-code main."""
    if ledger is None:
        from .ledger import FactoryLedger

        ledger = FactoryLedger()
    lock = ledger.lock_status("wiki")
    if not lock or not lock.get("holder"):
        raise RuntimeError("Refusing wiki push: global 'wiki' lock is not held.")
    holder = str(lock["holder"])
    if lane_id and holder != lane_id:
        raise RuntimeError(f"Refusing wiki push: global 'wiki' lock is held by {holder!r}, not {lane_id!r}.")

    status = _git(wt, "status", "--porcelain").stdout.strip()
    if status:
        raise RuntimeError("Refusing wiki push: wiki worktree has uncommitted changes.")

    fetch_proc = _git(wt, "fetch", remote)
    if fetch_proc.returncode != 0:
        raise RuntimeError(f"git fetch {remote} failed: {fetch_proc.stderr.strip()}")

    remote_ref = f"{remote}/{base_branch}"
    if _git(wt, "rev-parse", "--verify", "--quiet", remote_ref).returncode != 0:
        raise RuntimeError(f"Missing remote ref {remote_ref} in wiki worktree.")

    changed_proc = _git(wt, "diff", "--name-only", f"{remote_ref}..HEAD")
    if changed_proc.returncode != 0:
        raise RuntimeError(f"git diff --name-only failed: {changed_proc.stderr.strip()}")
    changed_files = [ln.strip() for ln in changed_proc.stdout.splitlines() if ln.strip()]
    disallowed = [p for p in changed_files if not p.startswith("RW/")]
    if disallowed:
        raise RuntimeError(f"Refusing wiki push: edits outside RW/ are forbidden: {disallowed[:5]}")

    head_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    cur_branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    push_proc = _git(wt, "push", remote, f"HEAD:refs/heads/{base_branch}")
    if push_proc.returncode != 0:
        raise RuntimeError(f"wiki git push failed: {push_proc.stderr.strip() or push_proc.stdout.strip()}")

    ls_proc = _git(wt, "ls-remote", remote, f"refs/heads/{base_branch}")
    if ls_proc.returncode != 0 or not ls_proc.stdout.strip():
        raise RuntimeError(f"wiki ls-remote verification failed: {ls_proc.stderr.strip()}")
    remote_sha = ls_proc.stdout.strip().split()[0]
    if remote_sha != head_sha:
        raise RuntimeError(f"Wiki remote verification mismatch: HEAD {head_sha} != {remote}/{base_branch} {remote_sha}")

    cleaned = False
    if cleanup and (wt / ".git").is_file():
        cwd = Path.cwd().resolve()
        if cwd != wt and wt not in cwd.parents:
            common = _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
            if common:
                main_repo = Path(common).resolve().parent
                rm = _git(main_repo, "worktree", "remove", str(wt))
                if rm.returncode == 0:
                    cleaned = True
                    if cur_branch and cur_branch not in ("HEAD", base_branch):
                        _git(main_repo, "update-ref", "-d", f"refs/heads/{cur_branch}", head_sha)

    return {
        "status": "wiki_pushed",
        "lane_id": holder,
        "remote": remote,
        "branch": base_branch,
        "commit_sha": head_sha,
        "remote_sha": remote_sha,
        "remote_verified": True,
        "files_changed": changed_files,
        "worktree_cleaned": cleaned,
    }


def deliver_push(
    worktree: str | Path,
    *,
    squash: bool = False,
    commit_message: str | None = None,
    commit_msg_file: str | Path | None = None,
    branch_only: bool = False,
    remote: str = "origin",
    ledger: Any | None = None,
    lane_id: str | None = None,
    cleanup: bool = False,
    base_branch: str = "main",
) -> dict[str, Any]:
    """Verify PASS review (task) or RW-only + wiki lock (wiki), then perform a non-force push."""
    wt = Path(worktree).resolve()
    fdir = wt / FACTORY_DIR_NAME
    task = read_json(fdir / "task.json")
    if not task:
        if _is_wiki_repo(wt, remote):
            return _deliver_wiki_push(
                wt,
                ledger=ledger,
                lane_id=lane_id,
                remote=remote,
                base_branch=base_branch,
                cleanup=cleanup,
            )
        raise RuntimeError(f"Missing or invalid {fdir / 'task.json'}")

    delivery_mode = str(task.get("delivery_mode") or "")
    if delivery_mode not in ("deliver", "pr"):
        raise RuntimeError(
            f"Refusing deliver-push: task delivery_mode is {delivery_mode!r} (expected 'deliver' or 'pr')."
        )

    pf = preflight_candidate(wt, write_artifact=False)
    if pf.get("has_blocker"):
        raise RuntimeError("Refusing deliver-push: .factory/blocker.json is active.")
    if not pf.get("sha_consistent"):
        raise RuntimeError("Refusing deliver-push: frozen diff/candidate/checks SHA-256 mismatch.")
    if not pf.get("all_checks_passed"):
        raise RuntimeError("Refusing deliver-push: checks.json does not record all_passed=true.")

    verdict = parse_review(wt)
    cand_sha = str(pf["diff_sha256"])
    if verdict is None or verdict.verdict != "PASS":
        got = verdict.verdict if verdict else "missing"
        raise RuntimeError(f"Refusing deliver-push: .factory/review.md verdict is {got!r} (expected 'PASS').")
    if not verdict.candidate_sha256 or verdict.candidate_sha256 != cand_sha:
        raise RuntimeError(
            f"Refusing deliver-push: review.md SHA {verdict.candidate_sha256!r} != frozen candidate SHA {cand_sha!r}."
        )

    repo_root = Path(str(task.get("repo_root") or "")).resolve()
    base_branch = str(task.get("base_branch") or "main")
    lane_branch = str(task.get("branch") or "")
    policy = task.get("repo_policy") if isinstance(task.get("repo_policy"), dict) else {}
    delivery_style = str(policy.get("delivery_style") or "")
    if repo_root.is_dir():
        try:
            from .repo_policy import resolve_repo_policy

            delivery_style = resolve_repo_policy(repo_root).delivery_style
        except Exception:
            pass

    use_branch_push = branch_only or delivery_mode == "pr" or delivery_style in ("server_pr_ship", "pr_ci")
    if use_branch_push:
        if not lane_branch or lane_branch in (base_branch, "main", "master"):
            raise RuntimeError(f"Refusing branch push: invalid feature branch {lane_branch!r}.")
        if pf.get("dirty_non_factory"):
            raise RuntimeError(f"Commit worktree changes before deliver-push: {pf['dirty_non_factory'][:5]}")
        push_feature_branch(
            wt,
            remote=remote,
            lane_branch=lane_branch,
            base_branch=base_branch,
            allow_force_with_lease=True,
        )
        fetch_proc = _git(wt, "fetch", remote, lane_branch)
        if fetch_proc.returncode != 0:
            raise RuntimeError(f"git fetch verification failed: {fetch_proc.stderr.strip()}")
        local_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
        remote_sha = _git(wt, "rev-parse", f"{remote}/{lane_branch}").stdout.strip()
        if not local_sha or local_sha != remote_sha:
            raise RuntimeError(f"Remote verification mismatch: local {local_sha} != {remote}/{lane_branch} {remote_sha}")
        result = {
            "status": "delivered" if delivery_mode == "pr" else "pushed_branch",
            "mode": delivery_mode,
            "delivery_style": delivery_style,
            "remote": remote,
            "branch": lane_branch,
            "commit_sha": local_sha,
            "remote_sha": remote_sha,
            "remote_verified": True,
            "candidate_sha256": cand_sha,
        }
        write_json(fdir / "delivery.json", result)
        return result

    if not repo_root.is_dir():
        raise RuntimeError(f"Target repository root not found: {repo_root}")

    from .git_freshness import repo_git_lock

    with repo_git_lock(repo_root, blocking=True, timeout_s=30.0) as locked:
        if not locked:
            raise RuntimeError(f"Refusing push: {repo_root} git lock is held by another operation.")
        cur_branch = _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur_branch != base_branch:
            raise RuntimeError(f"Refusing push: {repo_root} is on {cur_branch!r}, expected {base_branch!r}.")
        main_status = _git(repo_root, "status", "--porcelain").stdout.strip()
        if main_status:
            raise RuntimeError(f"Refusing push: {repo_root} has uncommitted changes.")

        fetch_pre = _git(repo_root, "fetch", remote)
        if fetch_pre.returncode != 0:
            raise RuntimeError(f"git fetch {remote} failed: {fetch_pre.stderr.strip()}")

        delivered_commit: str | None = None
        lane_head = _git(wt, "rev-parse", "HEAD").stdout.strip()
        if squash:
            if not lane_branch:
                raise RuntimeError("Missing task branch in .factory/task.json for --squash.")
            if pf.get("dirty_non_factory"):
                raise RuntimeError(f"Commit worktree changes before --squash: {pf['dirty_non_factory'][:5]}")
            if _git(repo_root, "rev-parse", "--verify", "--quiet", f"{remote}/{base_branch}").returncode == 0:
                ff = _git(repo_root, "merge", "--ff-only", f"{remote}/{base_branch}")
                if ff.returncode != 0:
                    raise RuntimeError(f"Cannot fast-forward {base_branch} to {remote}/{base_branch}: {ff.stderr.strip()}")
            sq = _git(repo_root, "merge", "--squash", lane_branch)
            if sq.returncode != 0:
                _git(repo_root, "reset", "--merge")
                raise RuntimeError(f"git merge --squash {lane_branch} failed: {sq.stderr.strip() or sq.stdout.strip()}")
            if commit_msg_file is not None:
                cm = _git(repo_root, "commit", "-F", str(Path(commit_msg_file).resolve()))
            else:
                msg = (commit_message or "").strip() or f"feat: {task.get('title') or task.get('issue_id') or lane_branch}"
                cm = _git(repo_root, "commit", "-m", msg)
            if cm.returncode != 0:
                raise RuntimeError(f"git commit failed after squash: {cm.stderr.strip() or cm.stdout.strip()}")
        else:
            if not lane_head:
                raise RuntimeError("Refusing non-squash push: could not resolve lane HEAD.")
            anc = _git(repo_root, "merge-base", "--is-ancestor", lane_head, base_branch)
            if anc.returncode != 0:
                raise RuntimeError(
                    f"Refusing non-squash push: lane HEAD {lane_head} is not an ancestor of {base_branch}; "
                    "the lane's commits would not be delivered. Merge the lane branch first."
                )
            delivered_commit = lane_head

        push_proc = _git(repo_root, "push", remote, base_branch)
        if push_proc.returncode != 0:
            raise RuntimeError(f"git push {remote} {base_branch} failed: {push_proc.stderr.strip() or push_proc.stdout.strip()}")
        fetch_post = _git(repo_root, "fetch", remote)
        if fetch_post.returncode != 0:
            raise RuntimeError(f"git fetch verification failed: {fetch_post.stderr.strip()}")
        local_sha = _git(repo_root, "rev-parse", base_branch).stdout.strip()
        remote_sha = _git(repo_root, "rev-parse", f"{remote}/{base_branch}").stdout.strip()
        if not local_sha or local_sha != remote_sha:
            raise RuntimeError(f"Remote verification mismatch: {base_branch} {local_sha} != {remote}/{base_branch} {remote_sha}")

    result = {
        "status": "delivered",
        "mode": delivery_mode,
        "delivery_style": delivery_style,
        "remote": remote,
        "branch": base_branch,
        "commit_sha": delivered_commit or local_sha,
        "remote_sha": remote_sha,
        "remote_verified": True,
        "candidate_sha256": cand_sha,
        **({"squash": True, "source_sha": lane_head} if squash and lane_head else {}),
    }
    write_json(fdir / "delivery.json", result)
    return result


def assess_honcho_closeout(
    closeout: Mapping[str, Any] | None,
    *,
    delivery_mode: str = "deliver",
) -> dict[str, Any]:
    """Classify `.factory/closeout.json` Honcho persistence status as ok, skipped_trivial, missing, or failed."""
    if not isinstance(closeout, Mapping):
        return {"status": "missing", "ok": False, "reason": "missing closeout.json"}
    c_status = str(closeout.get("status") or "").strip().lower()
    if c_status == "skipped":
        reason = str(closeout.get("reason") or closeout.get("honcho") or "skipped").strip()
        if _HONCHO_FAILURE_RE.search(reason):
            return {"status": "failed", "ok": False, "reason": reason}
        return {"status": "skipped_trivial", "ok": True, "reason": reason}
    if c_status != "done":
        return {"status": "missing", "ok": False, "reason": f"unexpected closeout status: {c_status or 'empty'}"}

    honcho_raw = closeout.get("honcho")
    honcho_text = str(honcho_raw).strip() if honcho_raw is not None else ""
    if not honcho_text:
        if delivery_mode == "local-only":
            return {"status": "skipped_trivial", "ok": True, "reason": "local-only"}
        return {"status": "missing", "ok": False, "reason": "missing closeout.honcho summary"}
    if _HONCHO_FAILURE_RE.search(honcho_text):
        return {"status": "failed", "ok": False, "reason": honcho_text}
    return {"status": "ok", "ok": True, "reason": honcho_text}
