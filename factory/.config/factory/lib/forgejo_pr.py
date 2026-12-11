"""Built-in Forgejo PR delivery workflow for `pr_ci` factory lanes."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from .artifacts import (
    FACTORY_DIR_NAME,
    _git,
    parse_review,
    preflight_candidate,
    push_feature_branch,
    read_json,
    write_json,
)
from .llm_router import request_json_with_socks_fallback

DEFAULT_CHECKS_TIMEOUT = 1200.0
DEFAULT_POLL_INTERVAL = 15.0
DEFAULT_APPEAR_TIMEOUT = 120.0
DEFAULT_SETTLE_SECONDS = 15.0
DEFAULT_API_TIMEOUT = 60.0
DEFAULT_API_ATTEMPTS = 4
DEFAULT_API_RETRY_DELAY = 2.0

_WIP_TITLE_RE = re.compile(r"^\s*(?:wip|draft)(?:\s*:|\s+)", re.IGNORECASE)
_REMOTE_URL_RE = re.compile(
    r"^(?:(?:https?|ssh)://)?(?:[^@/]+@)?([^:/]+)(?::\d+)?[:/](.+?)(?:\.git)?/?$"
)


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
        attempts: int = DEFAULT_API_ATTEMPTS,
        retry_delay: float = DEFAULT_API_RETRY_DELAY,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout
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
    ) -> Any:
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
                    self.timeout,
                    response_label="Forgejo API",
                    allow_empty=True,
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                can_retry = (
                    method == "GET"
                    and attempt < self.attempts
                    and (exc.code in (429, 502, 503, 504) or (exc.code == 404 and retry_404))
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

    def list_pulls(self, repo: str, *, state: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"state": state, "limit": limit})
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
    ) -> Any:
        payload = {
            "Do": "squash",
            "MergeTitleField": title,
            "MergeMessageField": message,
            "head_commit_id": head_commit_id,
            "delete_branch_after_merge": delete_branch_after_merge,
        }
        return self.request("POST", f"repos/{repo}/pulls/{number}/merge", payload)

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
    for pr in client.list_pulls(repo, state="closed", limit=50):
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
        pending = [ctx for ctx, st in evaluated.items() if st not in ("success", "failure", "error")]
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
    pending = [ctx for ctx, st in relevant.items() if st not in ("success", "failure", "error")]
    if failed or combined_state in ("failure", "error"):
        return "failed", relevant, failed or ["combined_status"], pending, urls
    if pending or combined_state == "pending":
        return "pending", relevant, failed, pending or ["combined_status"], urls
    return "success", relevant, failed, pending, urls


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
    no_merge: bool = False,
    required_checks: list[str] | None = None,
    checks_timeout: float = DEFAULT_CHECKS_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    appear_timeout: float = DEFAULT_APPEAR_TIMEOUT,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    delete_branch_after_merge: bool = True,
    client: ForgejoClient | None = None,
    repo_slug: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
    fetch_logs: bool = True,
    log_collector: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Push reviewed branch, open/reuse Forgejo PR, wait for PR CI, and squash-merge on green."""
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
    lane_branch = str(task.get("branch") or "")
    if not lane_branch or lane_branch in (base_branch, "main", "master"):
        raise RuntimeError(f"Refusing deliver-pr: invalid feature branch {lane_branch!r}.")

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
            client = ForgejoClient(api_base, load_forgejo_token(), sleep_fn=sleep_fn)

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
                write_json(
                    fdir / "delivery.json",
                    {
                        **pr_state_doc,
                        "status": "ci_timeout",
                        "ci_state": "missing",
                    },
                )
                raise RuntimeError(
                    f"No CI statuses appeared for PR #{pr_number} ({head_sha[:12]}) "
                    f"within {int(appear_timeout)}s — PR: {pr_url}"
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
        if wait_s > 0:
            sleep_fn(wait_s)

    # If delivery_mode == "pr" or --no-merge, stop cleanly with green PR CI.
    if no_merge or delivery_mode == "pr":
        result = {
            **pr_state_doc,
            "status": "delivered" if delivery_mode == "pr" else "pr_ci_passed",
            "ci_state": "success",
            "ci_checks": evaluated_checks,
        }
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
        try:
            client.merge_pull(
                repo_slug,
                pr_number,
                title=merge_title,
                message=pr_body,
                head_commit_id=head_sha,
                delete_branch_after_merge=delete_branch_after_merge,
            )
        except ForgejoAPIError:
            check_pr = client.get_pull(repo_slug, pr_number)
            if not check_pr.get("merged"):
                raise
            pre_merge_pr = check_pr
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
        "ci_state": "success",
        "ci_checks": evaluated_checks,
        "branch_deleted_remote": bool(delete_branch_after_merge),
    }
    write_json(fdir / "delivery.json", result)
    log(f"PR #{pr_number} squash-merged into {base_branch} as {final_sha[:12]} ({pr_url})")
    return result
