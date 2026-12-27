"""Built-in Forgejo PR delivery workflow for `pr_ci` factory lanes."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

try:
    import yaml
except ImportError:
    yaml = None

from .artifacts import (
    FACTORY_DIR_NAME,
    _git,
    parse_review,
    preflight_candidate,
    push_feature_branch,
    read_json,
    validate_feature_branch_name,
    write_json,
)
from .llm_router import request_json_with_socks_fallback

DEFAULT_CHECKS_TIMEOUT = 1200.0
DEFAULT_POLL_INTERVAL = 15.0
DEFAULT_APPEAR_TIMEOUT = 120.0
DEFAULT_SETTLE_SECONDS = 15.0
DEFAULT_API_TIMEOUT = 60.0
DEFAULT_MERGE_TIMEOUT = 180.0
DEFAULT_MERGE_RECOVERY_ATTEMPTS = 4
DEFAULT_MERGE_RECOVERY_DELAY = 3.0
DEFAULT_API_ATTEMPTS = 4
DEFAULT_API_RETRY_DELAY = 2.0


def resolve_merge_timeout(override: float | None = None) -> float:
    """Resolve Forgejo PR merge timeout from explicit override, env var, or default."""
    if override is not None:
        val = float(override)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"merge_timeout must be a finite positive number, got {override!r}")
        return val
    raw = os.environ.get("FACTORY_FORGEJO_MERGE_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            val = 0.0
        if math.isfinite(val) and val > 0:
            return val
    return DEFAULT_MERGE_TIMEOUT

_WIP_TITLE_RE = re.compile(r"^\s*(?:wip|draft)(?:\s*:|\s+)", re.IGNORECASE)
_REMOTE_URL_RE = re.compile(
    r"^(?:(?:https?|ssh)://)?(?:[^@/]+@)?([^:/]+)(?::\d+)?[:/](.+?)(?:\.git)?/?$"
)

WORKFLOW_DIRS = (".forgejo/workflows", ".gitea/workflows", ".github/workflows")
_ALLOWED_PR_TRIGGER_KEYS = frozenset(
    {"paths", "paths-ignore", "branches", "branches-ignore", "types"}
)
_PR_TRIGGERS = ("pull_request", "pull_request_target")
_EXTGLOB_PREFIXES = ("@(", "+(", "*(", "?(", "!(")
_INVALID_PATH_CHARS = ("\x00", "\r", "\n")


def parse_forgejo_remote(
    remote_url: str,
    *,
    api_override: str | None = None,
    repo_override: str | None = None,
) -> tuple[str, str]:
    """Return (api_base_url, owner/repo) parsed from a git remote URL."""
    url = remote_url.strip()
    api_base = (api_override or os.environ.get("FORGEJO_API") or "").strip().rstrip("/")
    repo_slug = (repo_override or os.environ.get("FORGEJO_REPO") or "").strip().strip("/")
    if api_base and repo_slug:
        return api_base, repo_slug

    m = _REMOTE_URL_RE.match(url)
    if not m:
        raise RuntimeError(
            f"Cannot parse Forgejo remote URL {remote_url!r}; set FORGEJO_API and FORGEJO_REPO."
        )
    host = m.group(1)
    path = m.group(2).strip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise RuntimeError(f"Cannot extract owner/repo from remote URL {remote_url!r}.")
    slug = f"{parts[-2]}/{parts[-1]}"
    return api_base or f"https://{host}/api/v1", repo_slug or slug


def load_forgejo_token(token_file: Path | None = None) -> str:
    """Resolve Forgejo API token from FORGEJO_TOKEN or ~/.config/forgejo/token."""
    env_tok = os.environ.get("FORGEJO_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = token_file or (Path.home() / ".config/forgejo/token")
    try:
        tok = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"Missing Forgejo token: set FORGEJO_TOKEN or create {path} (mode 0600)."
        ) from exc
    if not tok:
        raise RuntimeError(f"Forgejo token file {path} is empty.")
    return tok


class ForgejoAPIError(RuntimeError):
    def __init__(self, method: str, path: str, status: int | None, body: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        detail = f"HTTP {status}" if status is not None else "transport error"
        snippet = body[:300].strip()
        msg = f"Forgejo API {method} {path} failed ({detail})"
        if snippet:
            msg = f"{msg}: {snippet}"
        super().__init__(msg)


class ForgejoClient:
    """Minimal stdlib Forgejo REST API v1 client with safe GET retries."""

    def __init__(
        self,
        api_base: str,
        token: str,
        *,
        timeout: float = DEFAULT_API_TIMEOUT,
        merge_timeout: float | None = None,
        attempts: int = DEFAULT_API_ATTEMPTS,
        retry_delay: float = DEFAULT_API_RETRY_DELAY,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.merge_timeout = resolve_merge_timeout(merge_timeout)
        self.attempts = max(1, attempts)
        self.retry_delay = max(0.0, retry_delay)
        self._sleep = sleep_fn

    def request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        retry_404: bool = True,
        timeout: float | None = None,
    ) -> Any:
        req_timeout = self.timeout if timeout is None else float(timeout)
        if not math.isfinite(req_timeout) or req_timeout <= 0:
            raise ValueError(f"timeout must be a finite positive number, got {req_timeout!r}")
        url = f"{self.api_base}/{path.lstrip('/')}"
        body_bytes = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/json",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        delay = self.retry_delay
        for attempt in range(1, self.attempts + 1):
            try:
                return request_json_with_socks_fallback(
                    method,
                    url,
                    headers,
                    body_bytes,
                    req_timeout,
                    response_label="Forgejo API",
                    allow_empty=True,
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                can_retry = (
                    method == "GET"
                    and attempt < self.attempts
                    and (exc.code in (429, 500, 502, 503, 504) or (exc.code == 404 and retry_404))
                )
                if not can_retry:
                    raise ForgejoAPIError(method, path, exc.code, err_body) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                can_retry = method == "GET" and attempt < self.attempts
                if not can_retry:
                    raise ForgejoAPIError(method, path, None, str(exc)) from exc
            if delay > 0:
                self._sleep(delay)
                delay *= 2.0
        raise ForgejoAPIError(method, path, None, "exhausted retries")

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 50,
        page: int = 1,
        sort: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "state": state,
            "limit": limit,
            "page": max(1, int(page)),
        }
        if sort:
            params["sort"] = sort
        query = urllib.parse.urlencode(params)
        data = self.request("GET", f"repos/{repo}/pulls?{query}")
        return data if isinstance(data, list) else []

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        data = self.request("GET", f"repos/{repo}/pulls/{number}")
        if not isinstance(data, dict):
            raise ForgejoAPIError("GET", f"repos/{repo}/pulls/{number}", None, "unexpected payload")
        return data

    def create_pull(
        self,
        repo: str,
        *,
        head: str,
        base: str,
        title: str,
        body: str,
    ) -> dict[str, Any]:
        data = self.request(
            "POST",
            f"repos/{repo}/pulls",
            {"head": head, "base": base, "title": title, "body": body},
        )
        if not isinstance(data, dict):
            raise ForgejoAPIError("POST", f"repos/{repo}/pulls", None, "unexpected payload")
        return data

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str,
        message: str,
        head_commit_id: str,
        delete_branch_after_merge: bool = True,
        merge_when_checks_succeed: bool = False,
        timeout: float | None = None,
    ) -> Any:
        payload: dict[str, Any] = {
            "Do": "squash",
            "MergeTitleField": title,
            "MergeMessageField": message,
            "head_commit_id": head_commit_id,
            "delete_branch_after_merge": delete_branch_after_merge,
        }
        if merge_when_checks_succeed:
            payload["merge_when_checks_succeed"] = True
        req_timeout = self.merge_timeout if timeout is None else resolve_merge_timeout(timeout)
        return self.request(
            "POST",
            f"repos/{repo}/pulls/{number}/merge",
            payload,
            timeout=req_timeout,
        )

    def update_pull_branch(self, repo: str, number: int) -> Any:
        """Merge the base branch into an outdated pull request branch."""
        return self.request("POST", f"repos/{repo}/pulls/{number}/update", {})

    def cancel_scheduled_merge(self, repo: str, number: int) -> bool:
        """Cancel any scheduled auto-merge on a pull request (idempotent on 404/405/409)."""
        try:
            self.request("DELETE", f"repos/{repo}/pulls/{number}/merge")
            return True
        except ForgejoAPIError as exc:
            if exc.status in (404, 405, 409):
                return False
            raise

    def get_branch_protection(self, repo: str, branch: str) -> dict[str, Any] | None:
        encoded = urllib.parse.quote(branch, safe="")
        try:
            data = self.request(
                "GET",
                f"repos/{repo}/branch_protections/{encoded}",
                retry_404=False,
            )
            return data if isinstance(data, dict) else None
        except ForgejoAPIError as exc:
            if exc.status == 404:
                return None
            raise

    def get_commit_status(self, repo: str, sha: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(sha, safe="")
        data = self.request("GET", f"repos/{repo}/commits/{encoded}/status")
        return data if isinstance(data, dict) else {}

    def list_commit_statuses(
        self,
        repo: str,
        sha: str,
        *,
        limit: int = 50,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """Paginate raw commit statuses (`GET repos/{repo}/statuses/{sha}`) until an empty page."""
        encoded = urllib.parse.quote(sha, safe="")
        safe_limit = max(1, min(100, int(limit)))
        out: list[dict[str, Any]] = []
        for page in range(1, max(1, int(max_pages)) + 1):
            query = urllib.parse.urlencode({"page": page, "limit": safe_limit})
            data = self.request("GET", f"repos/{repo}/statuses/{encoded}?{query}")
            if not isinstance(data, list) or not data:
                break
            out.extend(item for item in data if isinstance(item, dict))
            if len(data) < safe_limit:
                break
        return out

    def list_pull_files(self, repo: str, number: int, *, limit: int = 100) -> list[dict[str, Any]]:
        """List changed files for a pull request."""
        query = urllib.parse.urlencode({"limit": max(1, min(200, int(limit)))})
        data = self.request("GET", f"repos/{repo}/pulls/{int(number)}/files?{query}")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return []

    def get_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        encoded = urllib.parse.quote(branch, safe="")
        try:
            data = self.request("GET", f"repos/{repo}/branches/{encoded}", retry_404=False)
            return data if isinstance(data, dict) else None
        except ForgejoAPIError as exc:
            if exc.status == 404:
                return None
            raise

    def get_pull_diff(self, repo: str, number: int, *, max_bytes: int = 24576) -> str:
        """Fetch raw unified diff for a pull request (bounded read)."""
        url = f"{self.api_base}/repos/{repo}/pulls/{int(number)}.diff"
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "text/plain",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(max(1024, int(max_bytes)))
            return raw.decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError):
            return ""

    def list_action_tasks(
        self,
        repo: str,
        *,
        limit: int = 50,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """List Forgejo Actions tasks for a repo.

        ``page >= 1`` is mandatory on Forgejo 15: omitting ``page`` passes 0 to
        ``db.FindAndCount``, which skips SQL ``LIMIT`` and scans the entire repo
        task history.
        """
        safe_page = max(1, int(page))
        safe_limit = max(1, min(100, int(limit)))
        query = urllib.parse.urlencode({"limit": safe_limit, "page": safe_page})
        data = self.request("GET", f"repos/{repo}/actions/tasks?{query}")
        if isinstance(data, dict):
            runs = data.get("workflow_runs")
            if isinstance(runs, list):
                return [r for r in runs if isinstance(r, dict)]
        return []


def _find_open_pr(
    client: ForgejoClient,
    repo: str,
    *,
    head_branch: str,
    base_branch: str,
) -> dict[str, Any] | None:
    for pr in client.list_pulls(repo, state="open", limit=50):
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        if head.get("ref") == head_branch and base.get("ref") == base_branch:
            return pr
    return None


def _find_merged_pr(
    client: ForgejoClient,
    repo: str,
    *,
    head_branch: str,
    base_branch: str,
    head_sha: str,
) -> dict[str, Any] | None:
    for pr in client.list_pulls(repo, state="closed", limit=50, sort="recentupdate"):
        if not pr.get("merged"):
            continue
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        if (
            head.get("ref") == head_branch
            and base.get("ref") == base_branch
            and head.get("sha") == head_sha
        ):
            return pr
    return None


def _extract_status_map(combined: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Return ({context: status}, {context: target_url}) from Forgejo combined status."""
    statuses: dict[str, str] = {}
    urls: dict[str, str] = {}
    for entry in combined.get("statuses") or []:
        if not isinstance(entry, Mapping):
            continue
        ctx = str(entry.get("context") or "").strip()
        if not ctx:
            continue
        statuses[ctx] = str(entry.get("status") or "").strip().lower()
        target_url = str(entry.get("target_url") or "").strip()
        if target_url:
            urls[ctx] = target_url
    return statuses, urls


def _select_pr_contexts(statuses: Mapping[str, str]) -> dict[str, str]:
    pr_only = {
        ctx: st
        for ctx, st in statuses.items()
        if "(pull_request" in ctx.lower()
    }
    return pr_only if pr_only else dict(statuses)


def _evaluate_checks(
    combined: Mapping[str, Any],
    required_contexts: list[str],
) -> tuple[str, dict[str, str], list[str], list[str], dict[str, str]]:
    """Return (verdict, evaluated_map, failed_contexts, pending_contexts, target_urls)."""
    all_statuses, urls = _extract_status_map(combined)
    combined_state = str(combined.get("state") or "").strip().lower()

    if required_contexts:
        evaluated = {ctx: all_statuses.get(ctx, "missing") for ctx in required_contexts}
        failed = [ctx for ctx, st in evaluated.items() if st in ("failure", "error")]
        pending = [ctx for ctx, st in evaluated.items() if st not in ("success", "skipped", "failure", "error")]
        if failed:
            return "failed", evaluated, failed, pending, urls
        if pending:
            return "pending", evaluated, failed, pending, urls
        return "success", evaluated, failed, pending, urls

    if not all_statuses:
        if combined_state in ("failure", "error"):
            return "failed", {}, ["combined_status"], [], urls
        return "empty", {}, [], [], urls

    relevant = _select_pr_contexts(all_statuses)
    failed = [ctx for ctx, st in relevant.items() if st in ("failure", "error")]
    pending = [ctx for ctx, st in relevant.items() if st not in ("success", "skipped", "failure", "error")]
    if failed or combined_state in ("failure", "error"):
        return "failed", relevant, failed or ["combined_status"], pending, urls
    if pending or combined_state == "pending":
        return "pending", relevant, failed, pending or ["combined_status"], urls
    return "success", relevant, failed, pending, urls


def _find_char_class_end(pattern: str, start: int) -> int:
    n = len(pattern)
    k = start + 1
    if k < n and pattern[k] in ("!", "^"):
        k += 1
    if k < n and pattern[k] == "]":
        k += 1
    while k < n:
        if pattern[k] == "]":
            return k
        k += 1
    return -1


def _expand_braces(pattern: str, *, max_expansions: int = 64) -> list[str]:
    groups: list[tuple[int, int, list[str]]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "[":
            end = _find_char_class_end(pattern, i)
            if end < 0:
                raise ValueError(f"Unclosed character class in pattern {pattern!r}")
            i = end + 1
            continue
        if ch == "}":
            raise ValueError(f"Unbalanced '}}' in pattern {pattern!r}")
        if ch == "{":
            j = i + 1
            while j < n and pattern[j] != "}":
                if pattern[j] == "{":
                    raise ValueError(f"Nested braces not supported in pattern {pattern!r}")
                j += 1
            if j >= n:
                raise ValueError(f"Unbalanced '{{' in pattern {pattern!r}")
            inner = pattern[i + 1 : j]
            if not inner:
                raise ValueError(f"Empty brace group in pattern {pattern!r}")
            if "[" in inner or "]" in inner:
                raise ValueError(f"Character class inside braces not supported in pattern {pattern!r}")
            options = inner.split(",")
            if any(opt == "" for opt in options):
                raise ValueError(f"Empty brace option in pattern {pattern!r}")
            groups.append((i, j, options))
            i = j + 1
            continue
        i += 1

    if not groups:
        return [pattern]

    total = 1
    for _, _, opts in groups:
        total *= len(opts)
        if total > max_expansions:
            raise ValueError(
                f"Brace expansion exceeds limit ({max_expansions}) in pattern {pattern!r}"
            )

    segments: list[list[str]] = []
    pos = 0
    for start, end, opts in groups:
        if start > pos:
            segments.append([pattern[pos:start]])
        segments.append(opts)
        pos = end + 1
    if pos < n:
        segments.append([pattern[pos:]])

    results = [""]
    for seg in segments:
        results = [prefix + part for prefix in results for part in seg]
    return results


def _glob_to_regex(raw_pattern: str) -> str:
    if not raw_pattern:
        raise ValueError("Empty glob pattern")
    if any(ch in raw_pattern for ch in _INVALID_PATH_CHARS):
        raise ValueError(f"Control character in pattern {raw_pattern!r}")
    if "\\" in raw_pattern:
        raise ValueError(f"Backslash not supported in pattern {raw_pattern!r}")
    if "***" in raw_pattern:
        raise ValueError(f"Triple asterisk not supported in pattern {raw_pattern!r}")
    if any(prefix in raw_pattern for prefix in _EXTGLOB_PREFIXES):
        raise ValueError(f"Extglob syntax not supported in pattern {raw_pattern!r}")

    p = raw_pattern[2:] if raw_pattern.startswith("./") else raw_pattern
    if not p:
        raise ValueError(f"Empty pattern after stripping './': {raw_pattern!r}")
    if p.startswith("/"):
        raise ValueError(f"Leading '/' not supported in pattern {raw_pattern!r}")
    if p.endswith("/"):
        raise ValueError(f"Trailing '/' not supported in pattern {raw_pattern!r}")
    if any(seg in ("", ".", "..") for seg in p.split("/")):
        raise ValueError(f"Unsupported path segment in pattern {raw_pattern!r}")

    out: list[str] = []
    i = 0
    n = len(p)
    while i < n:
        if p[i : i + 3] == "**/" and (i == 0 or p[i - 1] == "/"):
            out.append("(?:.*/)?")
            i += 3
        elif p[i:] == "/**":
            out.append("/.*")
            i += 3
        elif p[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif p[i] == "*":
            out.append("[^/]*")
            i += 1
        elif p[i] == "?":
            out.append("[^/]")
            i += 1
        elif p[i] == "[":
            end = _find_char_class_end(p, i)
            if end < 0:
                raise ValueError(f"Unclosed character class in pattern {raw_pattern!r}")
            raw_inner = p[i + 1 : end]
            if not raw_inner:
                raise ValueError(f"Empty character class in pattern {raw_pattern!r}")
            if raw_inner.startswith("!"):
                body = raw_inner[1:]
                if not body:
                    raise ValueError(f"Empty negated character class in pattern {raw_pattern!r}")
                inner = "^" + body
            elif raw_inner == "^":
                raise ValueError(f"Empty negated character class in pattern {raw_pattern!r}")
            else:
                inner = raw_inner
            if any(tok in inner for tok in ("[:", "[.", "[=")):
                raise ValueError(f"POSIX character class not supported in pattern {raw_pattern!r}")
            cls_expr = f"(?!/)[{inner}]"
            try:
                re.compile(cls_expr)
            except re.error as exc:
                raise ValueError(f"Invalid character class in pattern {raw_pattern!r}: {exc}") from exc
            out.append(cls_expr)
            i = end + 1
        else:
            out.append(re.escape(p[i]))
            i += 1

    return "".join(out)


def _compile_workflow_glob(pattern: str) -> re.Pattern[str]:
    if not pattern or not pattern.strip():
        raise ValueError("Empty or whitespace glob pattern")
    if any(ch in pattern for ch in _INVALID_PATH_CHARS):
        raise ValueError(f"Control character in pattern {pattern!r}")
    if "\\" in pattern:
        raise ValueError(f"Backslash not supported in pattern {pattern!r}")
    if any(prefix in pattern for prefix in _EXTGLOB_PREFIXES):
        raise ValueError(f"Extglob syntax not supported in pattern {pattern!r}")

    expanded = _expand_braces(pattern)
    alternatives = [_glob_to_regex(item) for item in expanded]
    if len(alternatives) == 1:
        regex_str = rf"\A{alternatives[0]}\Z"
    else:
        joined = "|".join(f"(?:{alt})" for alt in alternatives)
        regex_str = rf"\A(?:{joined})\Z"
    try:
        return re.compile(regex_str)
    except re.error as exc:
        raise ValueError(f"Invalid compiled glob pattern {pattern!r}: {exc}") from exc


def _compile_filter_rules(raw_patterns: Any) -> list[tuple[bool, re.Pattern[str]]]:
    if isinstance(raw_patterns, str):
        items: list[Any] = [raw_patterns]
    elif isinstance(raw_patterns, list) and raw_patterns:
        items = raw_patterns
    else:
        raise ValueError(f"Expected non-empty string or list, got {type(raw_patterns).__name__}")

    rules: list[tuple[bool, re.Pattern[str]]] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"Expected string pattern, got {type(item).__name__}")
        if not item or not item.strip():
            raise ValueError("Empty or whitespace pattern")
        if any(ch in item for ch in _INVALID_PATH_CHARS):
            raise ValueError(f"Control character in pattern {item!r}")
        if any(prefix in item for prefix in _EXTGLOB_PREFIXES):
            raise ValueError(f"Extglob syntax not supported in pattern {item!r}")
        is_neg = item.startswith("!")
        body = item[1:] if is_neg else item
        if not body or not body.strip():
            raise ValueError(f"Empty negated pattern {item!r}")
        if body.startswith("!"):
            raise ValueError(f"Double negation not supported in pattern {item!r}")
        rules.append((is_neg, _compile_workflow_glob(body)))

    if not any(not is_neg for is_neg, _ in rules):
        raise ValueError("Path filter must contain at least one positive pattern")
    return rules


def _matches_path_filter(
    changed_files: Sequence[str],
    *,
    mode: str,
    rules: Sequence[tuple[bool, re.Pattern[str]]],
) -> bool:
    if mode == "paths":
        for path in changed_files:
            matched = False
            for is_neg, regex in rules:
                if regex.match(path):
                    matched = not is_neg
            if matched:
                return True
        return False

    if mode == "paths-ignore":
        for path in changed_files:
            ignored = False
            for is_neg, regex in rules:
                if regex.match(path):
                    ignored = not is_neg
            if not ignored:
                return True
        return False

    raise ValueError(f"Unsupported path filter mode {mode!r}")


def evaluate_workflow_path_filters(
    worktree: Path,
    changed_files: Sequence[str],
) -> dict[str, Any]:
    """Deterministically check whether all PR-triggered workflows skip the PR's changed files."""
    pr_workflows: list[str] = []
    matched_workflows: list[str] = []
    normalized_files: list[str] = []

    def _fail(reason: str, detail: str = "") -> dict[str, Any]:
        return {
            "skip": False,
            "reason": reason,
            "detail": detail,
            "pr_workflows": list(pr_workflows),
            "matched_workflows": list(matched_workflows),
            "changed_files_count": len(normalized_files),
        }

    if yaml is None:
        return _fail("pyyaml_unavailable", "PyYAML is not installed")

    for raw_file in changed_files:
        if not isinstance(raw_file, str):
            return _fail("invalid_changed_file", f"non-string path {raw_file!r}")
        if not raw_file or any(ch in raw_file for ch in _INVALID_PATH_CHARS):
            return _fail("invalid_changed_file", repr(raw_file))
        norm = raw_file[2:] if raw_file.startswith("./") else raw_file
        if not norm or norm.startswith("/") or any(seg in ("", "..") for seg in norm.split("/")):
            return _fail("invalid_changed_file", repr(raw_file))
        normalized_files.append(norm)

    if not normalized_files:
        return _fail("no_changed_files", "PR diff contains zero changed files")

    normalized_set = set(normalized_files)
    for rel in normalized_files:
        if rel.lower().endswith((".yml", ".yaml")) and any(
            rel.startswith(f"{d}/") for d in WORKFLOW_DIRS
        ):
            if not (worktree / rel).is_file():
                return _fail("workflow_deleted_in_pr", rel)

    for rel_dir in WORKFLOW_DIRS:
        wf_dir = worktree / rel_dir
        if not wf_dir.exists():
            continue
        if not wf_dir.is_dir():
            return _fail("workflow_read_error", f"{rel_dir} is not a directory")
        try:
            entries = sorted(wf_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            return _fail("workflow_read_error", f"{rel_dir}: {exc}")

        for entry in entries:
            if not entry.name.lower().endswith((".yml", ".yaml")):
                continue
            rel_path = f"{rel_dir}/{entry.name}"
            if not entry.is_file():
                return _fail("workflow_read_error", f"{rel_path} is not a regular file")
            try:
                content = entry.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return _fail("workflow_read_error", f"{rel_path}: {exc}")

            try:
                doc = yaml.safe_load(content)
            except yaml.YAMLError as exc:
                return _fail("yaml_parse_error", f"{rel_path}: {exc}")

            if not isinstance(doc, dict):
                return _fail("yaml_parse_error", f"{rel_path}: expected top-level mapping")

            has_str_on = "on" in doc
            has_bool_on = True in doc
            if has_str_on and has_bool_on:
                return _fail("ambiguous_on_key", rel_path)
            if not has_str_on and not has_bool_on:
                return _fail("missing_on_key", rel_path)
            on_val = doc["on"] if has_str_on else doc[True]

            if isinstance(on_val, str):
                if on_val in _PR_TRIGGERS:
                    pr_workflows.append(rel_path)
                    return _fail("unfiltered_pr_workflow", f"{rel_path}: on: {on_val}")
                continue

            if isinstance(on_val, list):
                if any(not isinstance(item, str) for item in on_val):
                    return _fail("invalid_on_value", f"{rel_path}: non-string trigger in on list")
                if any(item in _PR_TRIGGERS for item in on_val):
                    pr_workflows.append(rel_path)
                    return _fail("unfiltered_pr_workflow", f"{rel_path}: on list includes PR trigger")
                continue

            if not isinstance(on_val, dict):
                return _fail("invalid_on_value", f"{rel_path}: unsupported on type {type(on_val).__name__}")

            present_triggers = [t for t in _PR_TRIGGERS if t in on_val]
            if not present_triggers:
                continue

            pr_workflows.append(rel_path)
            for trig in present_triggers:
                if trig == "pull_request_target" and rel_path in normalized_set:
                    return _fail("pull_request_target_modified_in_pr", rel_path)

                trig_cfg = on_val[trig]
                if trig_cfg is None:
                    return _fail("missing_path_filter", f"{rel_path}: {trig} has no filters")
                if not isinstance(trig_cfg, dict):
                    return _fail("invalid_on_value", f"{rel_path}: {trig} must be a mapping")

                unknown_keys = [
                    str(k)
                    for k in trig_cfg.keys()
                    if not isinstance(k, str) or k not in _ALLOWED_PR_TRIGGER_KEYS
                ]
                if unknown_keys:
                    return _fail(
                        "unsupported_pr_trigger_key",
                        f"{rel_path}: {trig}: {', '.join(sorted(unknown_keys))}",
                    )

                has_paths = "paths" in trig_cfg
                has_ignore = "paths-ignore" in trig_cfg
                if has_paths and has_ignore:
                    return _fail("both_paths_and_paths_ignore", f"{rel_path}: {trig}")
                if not has_paths and not has_ignore:
                    return _fail("missing_path_filter", f"{rel_path}: {trig}")

                mode = "paths" if has_paths else "paths-ignore"
                try:
                    rules = _compile_filter_rules(trig_cfg[mode])
                except ValueError as exc:
                    return _fail("invalid_path_pattern", f"{rel_path}: {trig}.{mode}: {exc}")

                if _matches_path_filter(normalized_files, mode=mode, rules=rules):
                    if rel_path not in matched_workflows:
                        matched_workflows.append(rel_path)

    if not pr_workflows:
        return _fail("no_pr_workflows_found", "no pull_request workflows found")
    if matched_workflows:
        return _fail("workflow_matched", ", ".join(matched_workflows))

    return {
        "skip": True,
        "reason": "no_pr_workflow_matched",
        "detail": "",
        "pr_workflows": pr_workflows,
        "matched_workflows": [],
        "changed_files_count": len(normalized_files),
    }


def _list_pr_changed_files(
    wt: Path,
    *,
    remote: str,
    base_branch: str,
    head_sha: str,
) -> list[str] | None:
    try:
        proc = _git(
            wt,
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            f"{remote}/{base_branch}...{head_sha}",
        )
    except UnicodeDecodeError:
        return None
    if proc.returncode != 0:
        return None
    if not proc.stdout:
        return []
    return [entry for entry in proc.stdout.split("\x00") if entry]


def _evaluate_pr_workflow_path_filters(
    wt: Path,
    *,
    remote: str,
    base_branch: str,
    head_sha: str,
) -> dict[str, Any]:
    changed_files = _list_pr_changed_files(
        wt,
        remote=remote,
        base_branch=base_branch,
        head_sha=head_sha,
    )
    if changed_files is None:
        return {
            "skip": False,
            "reason": "git_diff_failed",
            "detail": f"git diff --name-only --no-renames -z {remote}/{base_branch}...{head_sha}",
            "pr_workflows": [],
            "matched_workflows": [],
            "changed_files_count": 0,
        }
    return evaluate_workflow_path_filters(wt, changed_files)


def _resolve_required_contexts(
    client: ForgejoClient,
    repo: str,
    base_branch: str,
    task: Mapping[str, Any],
    explicit_required: list[str] | None,
) -> list[str]:
    if explicit_required:
        return [c.strip() for c in explicit_required if c and c.strip()]

    policy = task.get("repo_policy") if isinstance(task.get("repo_policy"), Mapping) else {}
    profile = policy.get("delivery_profile") if isinstance(policy.get("delivery_profile"), Mapping) else {}
    for key in ("required_pr_checks", "pr_checks", "required_checks"):
        vals = profile.get(key)
        if isinstance(vals, list) and vals:
            cleaned = [str(v).strip() for v in vals if str(v).strip()]
            if cleaned:
                return cleaned

    bp = client.get_branch_protection(repo, base_branch)
    if bp:
        contexts = bp.get("status_check_contexts")
        if isinstance(contexts, list):
            cleaned = [str(c).strip() for c in contexts if str(c).strip()]
            if cleaned:
                return cleaned
    return []


def _default_pr_title_and_body(
    wt: Path,
    *,
    remote: str,
    base_branch: str,
    task: Mapping[str, Any],
    cand_sha: str,
    title: str | None = None,
    body_file: str | Path | None = None,
) -> tuple[str, str]:
    resolved_title = (title or "").strip()
    if not resolved_title:
        subj = _git(wt, "log", "-1", "--format=%s").stdout.strip()
        resolved_title = subj or str(task.get("title") or task.get("issue_id") or "Factory delivery")
    if _WIP_TITLE_RE.match(resolved_title):
        raise RuntimeError(
            f"Refusing PR creation with WIP/Draft title {resolved_title!r}; Forgejo skips CI on draft PRs."
        )

    if body_file is not None:
        resolved_body = Path(body_file).read_text(encoding="utf-8").strip()
    else:
        count_proc = _git(wt, "rev-list", "--count", f"{remote}/{base_branch}..HEAD")
        ncommits = int(count_proc.stdout.strip()) if count_proc.returncode == 0 and count_proc.stdout.strip().isdigit() else 1
        if ncommits == 1:
            resolved_body = _git(wt, "log", "-1", "--format=%b").stdout.strip()
        else:
            resolved_body = _git(wt, "log", "--reverse", "--format=%B", f"{remote}/{base_branch}..HEAD").stdout.strip()

    issue_id = str(task.get("issue_id") or "").strip()
    footer_lines: list[str] = []
    if issue_id and issue_id not in resolved_body:
        footer_lines.append(f"Bead: `{issue_id}`")
    if cand_sha and cand_sha not in resolved_body:
        footer_lines.append(f"Reviewed candidate SHA-256: `{cand_sha}`")
    if footer_lines:
        sep = "\n\n" if resolved_body else ""
        resolved_body = f"{resolved_body}{sep}" + "\n".join(footer_lines)

    return resolved_title, resolved_body


def _is_merge_transport_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, ForgejoAPIError):
        return exc.status is None or exc.status in (502, 503, 504)
    return False


def _find_landed_commit_on_remote(
    wt: Path,
    *,
    remote: str,
    base_branch: str,
    pre_merge_remote_sha: str,
    head_sha: str,
) -> str | None:
    fetch = _git(wt, "fetch", "--prune", remote, base_branch)
    if fetch.returncode != 0:
        return None
    remote_ref = f"{remote}/{base_branch}"
    fetched_sha = _git(wt, "rev-parse", remote_ref).stdout.strip()
    if not fetched_sha:
        return None
    if head_sha:
        anc = _git(wt, "merge-base", "--is-ancestor", head_sha, remote_ref)
        if anc.returncode == 0:
            return fetched_sha
    if not pre_merge_remote_sha or fetched_sha == pre_merge_remote_sha or not head_sha:
        return None
    head_tree_proc = _git(wt, "rev-parse", f"{head_sha}^{{tree}}")
    base_tree_proc = _git(wt, "rev-parse", f"{pre_merge_remote_sha}^{{tree}}")
    if head_tree_proc.returncode != 0 or base_tree_proc.returncode != 0:
        return None
    head_tree = head_tree_proc.stdout.strip()
    base_tree = base_tree_proc.stdout.strip()
    if not head_tree or not base_tree or head_tree == base_tree:
        return None
    log_proc = _git(
        wt,
        "log",
        "-n",
        "20",
        "--format=%H %T",
        f"{pre_merge_remote_sha}..{remote_ref}",
    )
    if log_proc.returncode != 0:
        return None
    for line in log_proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == head_tree:
            return parts[0]
    return None


def _recover_merged_pr_after_merge_error(
    exc: BaseException,
    *,
    client: ForgejoClient,
    wt: Path,
    repo_slug: str,
    pr_number: int,
    pr_url: str,
    remote: str,
    lane_branch: str,
    base_branch: str,
    pre_merge_remote_sha: str,
    head_sha: str,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    log: Callable[[str], None],
    recovery_attempts: int = DEFAULT_MERGE_RECOVERY_ATTEMPTS,
    recovery_delay: float = DEFAULT_MERGE_RECOVERY_DELAY,
) -> dict[str, Any] | None:
    if not _is_merge_transport_timeout(exc):
        try:
            check_pr = client.get_pull(repo_slug, pr_number)
        except (ForgejoAPIError, TimeoutError):
            return None
        return check_pr if isinstance(check_pr, dict) and check_pr.get("merged") else None

    log(f"PR #{pr_number}: merge request hit transport/timeout error ({exc}); checking whether merge landed")
    attempts = max(1, int(recovery_attempts))
    delay = max(0.0, min(float(poll_interval), float(recovery_delay)))
    for attempt in range(1, attempts + 1):
        try:
            check_pr = client.get_pull(repo_slug, pr_number)
        except (ForgejoAPIError, TimeoutError):
            check_pr = None
        if isinstance(check_pr, dict) and check_pr.get("merged"):
            log(f"PR #{pr_number}: confirmed merged via API get_pull on recovery attempt {attempt}/{attempts}")
            return check_pr

        try:
            found_pr = _find_merged_pr(
                client,
                repo_slug,
                head_branch=lane_branch,
                base_branch=base_branch,
                head_sha=head_sha,
            )
        except (ForgejoAPIError, TimeoutError):
            found_pr = None
        if isinstance(found_pr, dict) and found_pr.get("merged"):
            log(f"PR #{pr_number}: confirmed merged via closed PR lookup on recovery attempt {attempt}/{attempts}")
            return found_pr

        landed_sha = _find_landed_commit_on_remote(
            wt,
            remote=remote,
            base_branch=base_branch,
            pre_merge_remote_sha=pre_merge_remote_sha,
            head_sha=head_sha,
        )
        if landed_sha:
            log(
                f"PR #{pr_number}: confirmed landed on {remote}/{base_branch} "
                f"as {landed_sha[:12]} via git fetch on recovery attempt {attempt}/{attempts}"
            )
            return {
                "number": pr_number,
                "merged": True,
                "merge_commit_sha": landed_sha,
                "html_url": pr_url,
            }

        if attempt < attempts and delay > 0:
            sleep_fn(delay)
    return None


def _verify_merge_on_remote(
    wt: Path,
    *,
    remote: str,
    base_branch: str,
    merge_commit_sha: str,
) -> str:
    fetch = _git(wt, "fetch", "--prune", remote, base_branch)
    if fetch.returncode != 0:
        raise RuntimeError(
            f"git fetch {remote} {base_branch} failed after PR merge: {fetch.stderr.strip()}"
        )
    remote_ref = f"{remote}/{base_branch}"
    remote_sha = _git(wt, "rev-parse", remote_ref).stdout.strip()
    if not remote_sha:
        raise RuntimeError(f"Could not resolve {remote_ref} after PR merge.")
    if merge_commit_sha:
        anc = _git(wt, "merge-base", "--is-ancestor", merge_commit_sha, remote_ref)
        if anc.returncode != 0:
            raise RuntimeError(
                f"Merged commit {merge_commit_sha} not found on {remote_ref} ({remote_sha})."
            )
    return remote_sha


def _compact_failed_tasks(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in report.get("failed_tasks") or []:
        if not isinstance(item, Mapping):
            continue
        out.append(
            {
                "task_id": item.get("task_id"),
                "run_number": item.get("run_number"),
                "job_name": item.get("job_name"),
                "status": item.get("status"),
                "exit_code": item.get("exit_code"),
                "failed_step": item.get("failed_step"),
                "log_path": item.get("log_path"),
                "log_available": bool(item.get("log_available")),
                "highlights": list(item.get("highlights") or [])[:8],
            }
        )
    return out


def _first_failure_hint(report: Mapping[str, Any]) -> str:
    for item in report.get("failed_tasks") or []:
        if not isinstance(item, Mapping):
            continue
        highlights = item.get("highlights") or []
        if highlights:
            return str(highlights[0]).strip()[:180]
        if item.get("failed_step"):
            return f"{item.get('job_name')}: failed step {item.get('failed_step')}"[:180]
    summary = str(report.get("combined_summary") or "").strip()
    if summary:
        return summary.splitlines()[0][:180]
    return ""


def deliver_pr(
    worktree: str | Path,
    *,
    title: str | None = None,
    body_file: str | Path | None = None,
    remote: str = "origin",
    branch: str | None = None,
    no_merge: bool = False,
    approve_merge: bool = False,
    required_checks: list[str] | None = None,
    checks_timeout: float = DEFAULT_CHECKS_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    appear_timeout: float = DEFAULT_APPEAR_TIMEOUT,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    merge_timeout: float | None = None,
    delete_branch_after_merge: bool = True,
    client: ForgejoClient | None = None,
    repo_slug: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
    fetch_logs: bool = True,
    log_collector: Callable[..., dict[str, Any]] | None = None,
    bridge_client: Any = None,
    use_ci_bridge: bool = True,
    bridge_wait_chunk: int = 45,
    fallback_poll_interval: float | None = None,
) -> dict[str, Any]:
    """Push reviewed branch, open/reuse Forgejo PR, wait for PR CI, and squash-merge on green."""
    if no_merge and approve_merge:
        raise ValueError("Cannot combine --no-merge and --approve-merge.")
    resolved_merge_timeout: float | None = (
        resolve_merge_timeout(merge_timeout) if merge_timeout is not None else None
    )
    log = log_fn or (lambda msg: print(f"[deliver-pr] {msg}", file=sys.stderr, flush=True))

    wt = Path(worktree).resolve()
    fdir = wt / FACTORY_DIR_NAME
    task = read_json(fdir / "task.json")
    if not task:
        raise RuntimeError(f"Missing or invalid {fdir / 'task.json'}")

    delivery_mode = str(task.get("delivery_mode") or "")
    if delivery_mode not in ("deliver", "pr"):
        raise RuntimeError(
            f"Refusing deliver-pr: task delivery_mode is {delivery_mode!r} (expected 'deliver' or 'pr')."
        )

    pf = preflight_candidate(wt, write_artifact=False)
    if pf.get("has_blocker"):
        raise RuntimeError("Refusing deliver-pr: .factory/blocker.json is active.")
    if not pf.get("sha_consistent"):
        raise RuntimeError("Refusing deliver-pr: frozen diff/candidate/checks SHA-256 mismatch.")
    if not pf.get("all_checks_passed"):
        raise RuntimeError("Refusing deliver-pr: checks.json does not record all_passed=true.")
    if pf.get("dirty_non_factory"):
        raise RuntimeError(
            f"Commit worktree changes before deliver-pr: {pf['dirty_non_factory'][:5]}"
        )

    verdict = parse_review(wt)
    cand_sha = str(pf["diff_sha256"])
    if verdict is None or verdict.verdict != "PASS":
        got = verdict.verdict if verdict else "missing"
        raise RuntimeError(
            f"Refusing deliver-pr: .factory/review.md verdict is {got!r} (expected 'PASS')."
        )
    if not verdict.candidate_sha256 or verdict.candidate_sha256 != cand_sha:
        raise RuntimeError(
            f"Refusing deliver-pr: review.md SHA {verdict.candidate_sha256!r} != frozen candidate SHA {cand_sha!r}."
        )

    base_branch = str(task.get("base_branch") or "main")
    explicit_branch = str(branch or "").strip()
    if explicit_branch:
        try:
            lane_branch = validate_feature_branch_name(explicit_branch, base_branch=base_branch)
        except ValueError as exc:
            raise RuntimeError(f"Refusing deliver-pr: {exc}") from exc
    else:
        lane_branch = str(task.get("branch") or "").strip()
        if not lane_branch or lane_branch in (base_branch, "main", "master"):
            raise RuntimeError(f"Refusing deliver-pr: invalid feature branch {lane_branch!r}.")
    cur_branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if not explicit_branch and cur_branch not in ("", "HEAD", lane_branch):
        raise RuntimeError(
            f"Refusing deliver-pr: checked-out branch {cur_branch!r} does not match task branch "
            f"{lane_branch!r}. Pass --branch {cur_branch} or switch back to {lane_branch}."
        )
    push_ref = f"HEAD:refs/heads/{lane_branch}" if (cur_branch and cur_branch != lane_branch) else None
    merge_mode = str(task.get("merge_mode") or "").strip().lower()

    policy = task.get("repo_policy") if isinstance(task.get("repo_policy"), Mapping) else {}
    delivery_style = str(policy.get("delivery_style") or "pr_ci")
    repo_root = Path(str(task.get("repo_root") or "")).resolve()
    if repo_root.is_dir():
        try:
            from .repo_policy import resolve_repo_policy

            delivery_style = resolve_repo_policy(repo_root).delivery_style
        except Exception:
            pass

    if client is None or not repo_slug:
        remote_url_proc = _git(wt, "remote", "get-url", remote)
        if remote_url_proc.returncode != 0 or not remote_url_proc.stdout.strip():
            raise RuntimeError(f"Cannot resolve git remote {remote!r} URL in {wt}.")
        api_base, parsed_slug = parse_forgejo_remote(
            remote_url_proc.stdout.strip(),
            repo_override=repo_slug,
        )
        repo_slug = repo_slug or parsed_slug
        if client is None:
            client = ForgejoClient(
                api_base,
                load_forgejo_token(),
                merge_timeout=resolved_merge_timeout,
                sleep_fn=sleep_fn,
            )

    head_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    if not head_sha:
        raise RuntimeError("Could not resolve local HEAD SHA.")

    fetch_base = _git(wt, "fetch", remote, base_branch)
    if fetch_base.returncode != 0:
        raise RuntimeError(
            f"git fetch {remote} {base_branch} failed: {fetch_base.stderr.strip()}"
        )

    # Idempotency: if this exact HEAD was already merged via a Forgejo PR, verify and record delivered.
    already_merged = _find_merged_pr(
        client,
        repo_slug,
        head_branch=lane_branch,
        base_branch=base_branch,
        head_sha=head_sha,
    )
    if already_merged is not None:
        pr_number = int(already_merged["number"])
        pr_url = str(already_merged.get("html_url") or "")
        merge_sha = str(already_merged.get("merge_commit_sha") or "")
        remote_sha = _verify_merge_on_remote(
            wt,
            remote=remote,
            base_branch=base_branch,
            merge_commit_sha=merge_sha,
        )
        result = {
            "status": "delivered",
            "mode": delivery_mode,
            "delivery_style": delivery_style,
            "remote": remote,
            "branch": base_branch,
            "source_branch": lane_branch,
            "source_sha": head_sha,
            "commit_sha": merge_sha or remote_sha,
            "merge_commit_sha": merge_sha or remote_sha,
            "remote_sha": remote_sha,
            "remote_verified": True,
            "candidate_sha256": cand_sha,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "ci_state": "success",
            "already_merged": True,
        }
        write_json(fdir / "delivery.json", result)
        log(f"PR #{pr_number} already merged as {(merge_sha or remote_sha)[:12]} ({pr_url})")
        return result

    ahead_proc = _git(wt, "rev-list", "--count", f"{remote}/{base_branch}..HEAD")
    ahead_count = (
        int(ahead_proc.stdout.strip())
        if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit()
        else 0
    )
    if ahead_count <= 0:
        raise RuntimeError(
            f"Refusing deliver-pr: {lane_branch} has no commits ahead of {remote}/{base_branch}."
        )

    # Step 1: push feature branch (with guarded --force-with-lease on factory/* NFF) and verify remote SHA.
    push_feature_branch(
        wt,
        remote=remote,
        lane_branch=lane_branch,
        base_branch=base_branch,
        allow_force_with_lease=True,
        push_ref=push_ref,
        log_fn=log,
    )
    fetch_branch = _git(wt, "fetch", remote, lane_branch)
    if fetch_branch.returncode != 0:
        raise RuntimeError(f"git fetch verification failed: {fetch_branch.stderr.strip()}")
    remote_branch_sha = _git(wt, "rev-parse", f"{remote}/{lane_branch}").stdout.strip()
    if remote_branch_sha != head_sha:
        raise RuntimeError(
            f"Remote branch verification mismatch: local {head_sha} != {remote}/{lane_branch} {remote_branch_sha}"
        )

    pr_title, pr_body = _default_pr_title_and_body(
        wt,
        remote=remote,
        base_branch=base_branch,
        task=task,
        cand_sha=cand_sha,
        title=title,
        body_file=body_file,
    )

    # Step 2: reuse existing open PR or create a ready PR.
    pr = _find_open_pr(client, repo_slug, head_branch=lane_branch, base_branch=base_branch)
    if pr is None:
        try:
            pr = client.create_pull(
                repo_slug,
                head=lane_branch,
                base=base_branch,
                title=pr_title,
                body=pr_body,
            )
            log(f"opened PR #{pr['number']}: {pr.get('html_url', '')}")
        except ForgejoAPIError:
            pr = _find_open_pr(client, repo_slug, head_branch=lane_branch, base_branch=base_branch)
            if pr is None:
                merged_now = _find_merged_pr(
                    client,
                    repo_slug,
                    head_branch=lane_branch,
                    base_branch=base_branch,
                    head_sha=head_sha,
                )
                if merged_now is not None:
                    pr_number = int(merged_now["number"])
                    pr_url = str(merged_now.get("html_url") or "")
                    merge_sha = str(merged_now.get("merge_commit_sha") or "")
                    remote_sha = _verify_merge_on_remote(
                        wt,
                        remote=remote,
                        base_branch=base_branch,
                        merge_commit_sha=merge_sha,
                    )
                    result = {
                        "status": "delivered",
                        "mode": delivery_mode,
                        "delivery_style": delivery_style,
                        "remote": remote,
                        "branch": base_branch,
                        "source_branch": lane_branch,
                        "source_sha": head_sha,
                        "commit_sha": merge_sha or remote_sha,
                        "merge_commit_sha": merge_sha or remote_sha,
                        "remote_sha": remote_sha,
                        "remote_verified": True,
                        "candidate_sha256": cand_sha,
                        "pr_number": pr_number,
                        "pr_url": pr_url,
                        "ci_state": "success",
                        "already_merged": True,
                    }
                    write_json(fdir / "delivery.json", result)
                    log(f"PR #{pr_number} merged concurrently as {(merge_sha or remote_sha)[:12]} ({pr_url})")
                    return result
                raise
            log(f"found open PR #{pr['number']} after create retry: {pr.get('html_url', '')}")
    else:
        log(f"reusing open PR #{pr['number']}: {pr.get('html_url', '')}")

    pr_number = int(pr["number"])
    pr_url = str(pr.get("html_url") or "")
    existing_title = str(pr.get("title") or "")
    if pr.get("draft") or _WIP_TITLE_RE.match(existing_title):
        raise RuntimeError(
            f"PR #{pr_number} ({pr_url}) is a draft/WIP ({existing_title!r}); "
            "Forgejo skips CI on draft PRs. Remove the draft/WIP prefix and re-run deliver-pr."
        )

    pr_state_doc: dict[str, Any] = {
        "status": "pr_open",
        "mode": delivery_mode,
        "delivery_style": delivery_style,
        "remote": remote,
        "branch": lane_branch,
        "base_branch": base_branch,
        "source_branch": lane_branch,
        "source_sha": head_sha,
        "commit_sha": head_sha,
        "remote_sha": remote_branch_sha,
        "remote_verified": True,
        "candidate_sha256": cand_sha,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "ci_state": "pending",
    }
    if merge_mode:
        pr_state_doc["merge_mode"] = merge_mode
    write_json(fdir / "delivery.json", pr_state_doc)

    # Step 3: poll PR CI commit statuses on exact head_sha.
    req_contexts = _resolve_required_contexts(
        client,
        repo_slug,
        base_branch,
        task,
        required_checks,
    )
    start_ts = clock()
    checks_deadline = start_ts + max(0.0, checks_timeout)
    appear_deadline = start_ts + max(0.0, appear_timeout)
    green_since: float | None = None
    green_snapshot: tuple[str, ...] | None = None
    last_summary: str | None = None
    evaluated_checks: dict[str, str] = {}
    final_ci_state = "success"
    path_filter_skip: dict[str, Any] | None = None

    active_bridge: Any = bridge_client
    bridge_warned = False
    bridge_seq = 0
    if active_bridge is None and use_ci_bridge and isinstance(client, ForgejoClient):
        try:
            from .ci_bridge import CIBridgeClient, resolve_ci_reader_auth

            resolve_ci_reader_auth()
            active_bridge = CIBridgeClient()
        except Exception as exc:
            log(f"PR #{pr_number}: ci-event-bridge unavailable, using Forgejo polling ({exc})")
            active_bridge = None
    if active_bridge is not None:
        try:
            init_snap = active_bridge.get_status(repo_slug, head_sha)
            if isinstance(init_snap, Mapping) and isinstance(init_snap.get("seq"), int):
                bridge_seq = max(bridge_seq, int(init_snap["seq"]))
        except Exception as exc:
            log(f"PR #{pr_number}: warning: ci-event-bridge initial status failed: {exc}")
            bridge_warned = True

    while True:
        cur_pr = client.get_pull(repo_slug, pr_number)
        if cur_pr.get("merged"):
            merge_sha = str(cur_pr.get("merge_commit_sha") or "")
            remote_sha = _verify_merge_on_remote(
                wt,
                remote=remote,
                base_branch=base_branch,
                merge_commit_sha=merge_sha,
            )
            result = {
                **pr_state_doc,
                "status": "delivered",
                "branch": base_branch,
                "commit_sha": merge_sha or remote_sha,
                "merge_commit_sha": merge_sha or remote_sha,
                "remote_sha": remote_sha,
                "ci_state": "success",
                "ci_checks": evaluated_checks,
            }
            write_json(fdir / "delivery.json", result)
            log(f"PR #{pr_number} merged externally as {(merge_sha or remote_sha)[:12]}")
            return result

        if str(cur_pr.get("state") or "").lower() == "closed":
            raise RuntimeError(f"PR #{pr_number} ({pr_url}) was closed without merging.")

        cur_head = str((cur_pr.get("head") or {}).get("sha") or "")
        if cur_head and cur_head != head_sha:
            raise RuntimeError(
                f"PR #{pr_number} head moved externally ({cur_head} != reviewed {head_sha})."
            )

        combined = client.get_commit_status(repo_slug, head_sha)
        verdict_ci, evaluated_checks, failed, pending, urls = _evaluate_checks(
            combined, req_contexts
        )
        now = clock()

        if verdict_ci == "failed":
            failed_details = [
                f"{ctx} ({urls[ctx]})" if ctx in urls else ctx for ctx in failed
            ]
            failed_urls = {ctx: urls[ctx] for ctx in failed if ctx in urls}
            failure_doc: dict[str, Any] = {
                **pr_state_doc,
                "status": "ci_failed",
                "ci_state": "failure",
                "ci_checks": evaluated_checks,
                "failed_checks": failed,
                "failed_check_urls": failed_urls,
            }
            hint = ""
            ci_report: dict[str, Any] | None = None
            if log_collector is not None or (fetch_logs and isinstance(client, ForgejoClient)):
                try:
                    collector = log_collector
                    if collector is None:
                        from .forgejo_logs import collect_ci_failure_report

                        collector = collect_ci_failure_report
                    ci_report = collector(
                        repo_slug=repo_slug,
                        client=client,
                        commit_sha=head_sha,
                        failed_checks=failed,
                        check_urls=failed_urls,
                        pr_number=pr_number,
                        pr_url=pr_url,
                        output_dir=fdir,
                    )
                except Exception as exc:
                    log(f"PR #{pr_number}: warning: CI log capture failed: {exc}")
            if isinstance(ci_report, Mapping):
                if ci_report.get("report_path"):
                    failure_doc["ci_failure_path"] = str(ci_report["report_path"])
                elif (fdir / "ci_failure.json").is_file():
                    failure_doc["ci_failure_path"] = str(fdir / "ci_failure.json")
                failure_doc["ci_failure_source"] = str(ci_report.get("source") or "unavailable")
                failure_doc["ci_failure_available"] = bool(ci_report.get("available"))
                failure_doc["failed_tasks"] = _compact_failed_tasks(ci_report)
                if ci_report.get("combined_summary"):
                    failure_doc["ci_failure_summary"] = str(ci_report["combined_summary"])[:1500]
                hint = _first_failure_hint(ci_report)
                if failure_doc.get("ci_failure_path"):
                    log(f"PR #{pr_number}: saved CI failure diagnostics to {failure_doc['ci_failure_path']}")
            write_json(fdir / "delivery.json", failure_doc)
            extra = f" | {hint}" if hint else ""
            report_ref = f" | logs: {failure_doc['ci_failure_path']}" if failure_doc.get("ci_failure_path") else ""
            raise RuntimeError(
                f"PR #{pr_number} CI failed on {head_sha[:12]}: {', '.join(failed_details)}{extra}{report_ref} — PR: {pr_url}"
            )

        if verdict_ci == "success":
            ctx_keys = tuple(sorted(evaluated_checks.keys()))
            if req_contexts or settle_seconds <= 0:
                log(f"PR #{pr_number} CI passed ({len(evaluated_checks)} checks)")
                break
            if green_since is None or green_snapshot != ctx_keys:
                green_since = now
                green_snapshot = ctx_keys
                log(
                    f"PR #{pr_number} {len(evaluated_checks)} check(s) green; "
                    f"confirming stability for {int(settle_seconds)}s"
                )
            elif (now - green_since) >= settle_seconds:
                log(f"PR #{pr_number} CI passed ({len(evaluated_checks)} checks stable)")
                break
        else:
            green_since = None
            green_snapshot = None
            if verdict_ci == "empty" and now >= appear_deadline:
                if req_contexts:
                    skip_eval: dict[str, Any] = {
                        "skip": False,
                        "reason": "required_checks_configured",
                        "detail": ", ".join(req_contexts),
                        "pr_workflows": [],
                        "matched_workflows": [],
                        "changed_files_count": 0,
                    }
                else:
                    skip_eval = _evaluate_pr_workflow_path_filters(
                        wt,
                        remote=remote,
                        base_branch=base_branch,
                        head_sha=head_sha,
                    )
                if skip_eval.get("skip") is True:
                    final_ci_state = "skipped_path_filter"
                    path_filter_skip = {
                        "reason": skip_eval["reason"],
                        "pr_workflows": skip_eval["pr_workflows"],
                        "changed_files_count": skip_eval["changed_files_count"],
                    }
                    log(
                        f"PR #{pr_number}: no CI statuses appeared within {int(appear_timeout)}s; "
                        f"all {len(skip_eval['pr_workflows'])} PR workflow(s) are path-filtered "
                        f"with zero matches ({skip_eval['changed_files_count']} changed file(s)), "
                        "skipping CI wait"
                    )
                    break
                reason = str(skip_eval.get("reason") or "unknown")
                detail = str(skip_eval.get("detail") or "")
                timeout_doc: dict[str, Any] = {
                    **pr_state_doc,
                    "status": "ci_timeout",
                    "ci_state": "missing",
                    "ci_path_filter_reason": reason,
                }
                if detail:
                    timeout_doc["ci_path_filter_detail"] = detail
                write_json(fdir / "delivery.json", timeout_doc)
                reason_suffix = f"{reason}: {detail}" if detail else reason
                raise RuntimeError(
                    f"No CI statuses appeared for PR #{pr_number} ({head_sha[:12]}) "
                    f"within {int(appear_timeout)}s ({reason_suffix}) — PR: {pr_url}"
                )
            summary = (
                "waiting for CI statuses to appear"
                if verdict_ci == "empty"
                else f"pending ({len(pending)}/{len(evaluated_checks)}): {', '.join(pending[:4])}"
            )
            if summary != last_summary:
                log(f"PR #{pr_number}: {summary}")
                last_summary = summary

        if now >= checks_deadline:
            write_json(
                fdir / "delivery.json",
                {
                    **pr_state_doc,
                    "status": "ci_timeout",
                    "ci_state": "timeout",
                    "ci_checks": evaluated_checks,
                    "pending_checks": pending,
                },
            )
            raise RuntimeError(
                f"PR #{pr_number} CI timed out after {int(checks_timeout)}s "
                f"(pending: {', '.join(pending) or 'none'}) — PR: {pr_url}"
            )

        wait_s = poll_interval
        if green_since is not None and settle_seconds > 0:
            remaining_settle = settle_seconds - (now - green_since)
            if remaining_settle > 0:
                wait_s = min(wait_s, remaining_settle)
        if active_bridge is not None:
            eff_fallback = (
                max(1.0, float(fallback_poll_interval))
                if fallback_poll_interval is not None
                else max(float(poll_interval), 45.0)
            )
            rem_cap = min(
                float(max(1, min(45, int(bridge_wait_chunk)))),
                eff_fallback,
                max(0.0, checks_deadline - now),
            )
            if verdict_ci == "empty" and now < appear_deadline:
                rem_cap = min(rem_cap, max(0.0, appear_deadline - now))
            if green_since is not None and settle_seconds > 0:
                rem_cap = min(rem_cap, max(0.0, settle_seconds - (now - green_since)))
            chunk_s = max(1, min(45, int(rem_cap)))
            try:
                wait_snap = active_bridge.wait_chunk(
                    repo_slug,
                    head_sha,
                    since=bridge_seq,
                    wait_seconds=chunk_s,
                )
                if isinstance(wait_snap, Mapping):
                    new_seq = wait_snap.get("seq")
                    if isinstance(new_seq, int) and new_seq > bridge_seq:
                        bridge_seq = new_seq
                bridge_warned = False
                continue
            except Exception as exc:
                if not bridge_warned:
                    log(f"PR #{pr_number}: warning: ci-event-bridge wait failed, falling back to polling: {exc}")
                    bridge_warned = True
        if wait_s > 0:
            sleep_fn(wait_s)

    # If delivery_mode == "pr" or --no-merge, stop cleanly with green PR CI.
    effective_no_merge = bool(no_merge) or (merge_mode == "review_pr" and not approve_merge)
    if effective_no_merge or delivery_mode == "pr":
        result = {
            **pr_state_doc,
            "status": "delivered" if delivery_mode == "pr" else "pr_ci_passed",
            "ci_state": final_ci_state,
            "ci_checks": evaluated_checks,
        }
        if path_filter_skip is not None:
            result["ci_path_filter_skip"] = path_filter_skip
        write_json(fdir / "delivery.json", result)
        return result

    # Step 4: re-verify PR head & mergeability, then squash-merge on Forgejo.
    pre_merge_pr = client.get_pull(repo_slug, pr_number)
    if pre_merge_pr.get("merged"):
        merge_sha = str(pre_merge_pr.get("merge_commit_sha") or "")
    else:
        pr_head_sha = str((pre_merge_pr.get("head") or {}).get("sha") or "")
        if pr_head_sha != head_sha:
            raise RuntimeError(
                f"Refusing merge: PR #{pr_number} head changed ({pr_head_sha} != {head_sha})."
            )
        if pre_merge_pr.get("mergeable") is False:
            raise RuntimeError(
                f"Refusing merge: PR #{pr_number} ({pr_url}) is not mergeable (merge conflict). "
                "Rebase/merge base branch, re-run checks, re-freeze, and re-review."
            )
        merge_title = (title or "").strip() or existing_title or pr_title
        pre_merge_remote_sha = _git(wt, "rev-parse", f"{remote}/{base_branch}").stdout.strip()
        merge_kwargs: dict[str, Any] = {
            "title": merge_title,
            "message": pr_body,
            "head_commit_id": head_sha,
            "delete_branch_after_merge": delete_branch_after_merge,
        }
        if resolved_merge_timeout is not None:
            merge_kwargs["timeout"] = resolved_merge_timeout
        try:
            client.merge_pull(repo_slug, pr_number, **merge_kwargs)
        except (ForgejoAPIError, TimeoutError) as exc:
            recovered = _recover_merged_pr_after_merge_error(
                exc,
                client=client,
                wt=wt,
                repo_slug=repo_slug,
                pr_number=pr_number,
                pr_url=pr_url,
                remote=remote,
                lane_branch=lane_branch,
                base_branch=base_branch,
                pre_merge_remote_sha=pre_merge_remote_sha,
                head_sha=head_sha,
                poll_interval=poll_interval,
                sleep_fn=sleep_fn,
                log=log,
            )
            if recovered is None:
                raise
            pre_merge_pr = recovered
        else:
            pre_merge_pr = client.get_pull(repo_slug, pr_number)
        if not pre_merge_pr.get("merged"):
            raise RuntimeError(
                f"Forgejo merge request returned without marking PR #{pr_number} merged ({pr_url})."
            )
        merge_sha = str(pre_merge_pr.get("merge_commit_sha") or "")

    remote_sha = _verify_merge_on_remote(
        wt,
        remote=remote,
        base_branch=base_branch,
        merge_commit_sha=merge_sha,
    )
    if delete_branch_after_merge:
        _git(wt, "update-ref", "-d", f"refs/remotes/{remote}/{lane_branch}")
    final_sha = merge_sha or remote_sha
    result = {
        "status": "delivered",
        "mode": delivery_mode,
        "delivery_style": delivery_style,
        "remote": remote,
        "branch": base_branch,
        "source_branch": lane_branch,
        "source_sha": head_sha,
        "commit_sha": final_sha,
        "merge_commit_sha": final_sha,
        "remote_sha": remote_sha,
        "remote_verified": True,
        "candidate_sha256": cand_sha,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "ci_state": final_ci_state,
        "ci_checks": evaluated_checks,
        "branch_deleted_remote": bool(delete_branch_after_merge),
    }
    if path_filter_skip is not None:
        result["ci_path_filter_skip"] = path_filter_skip
    write_json(fdir / "delivery.json", result)
    log(f"PR #{pr_number} squash-merged into {base_branch} as {final_sha[:12]} ({pr_url})")
    return result
