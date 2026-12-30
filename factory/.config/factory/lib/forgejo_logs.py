"""Forgejo Actions job log & runner log collector and failure normalizer.

Forgejo's REST API v1 does not expose Actions job logs directly, and web UI job
log routes require interactive session cookies. This module provides a narrow,
read-only capability boundary that:

1. Resolves Forgejo Actions tasks via ``GET /api/v1/repos/{owner}/{repo}/actions/tasks``
   with explicit ``page >= 1`` (required on Forgejo 15 to avoid an unpaginated
   full-history DB scan).
2. Fetches redacted task summaries and bounded logs from the in-cluster
   ``ci-event-bridge`` service via ``kube-apiserver`` ``services/proxy`` using
   the least-privilege ``0600`` ``bay-ci-reader.kubeconfig`` (zero
   ``kubectl exec deploy/forgejo``, zero fallback to ``~/.kube/config``).
3. Falls back to (or optionally attaches) filtered ``forgejo-runners`` pod logs
   when a job fails before log upload (runner OOM, crash, fetch timeout).
4. Redacts common secret patterns as defense-in-depth and extracts compact,
   structured failure diagnostics suitable for Jev Gate 5, Builder, and CEO.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping

from .artifacts import FACTORY_DIR_NAME, _git, read_json, write_json
from .ci_bridge import (
    CIBridgeClient,
    CIBridgeError,
    DEFAULT_LOG_MAX_BYTES,
    SECRET_REDACT_PATTERNS as _SECRET_REDACT_PATTERNS,
    redact_secrets,
)
from .forgejo_pr import ForgejoClient, load_forgejo_token, parse_forgejo_remote

SCHEMA_VERSION = 1

DEFAULT_KUBE_CONTEXT = "bay"
DEFAULT_RUNNERS_NAMESPACE = "forgejo-runners"
DEFAULT_RUNNER_DEPLOYMENTS = ("deploy/forgejo-runner", "deploy/forgejo-runner-large")
DEFAULT_ACTIONS_LOG_ROOT = "/data/actions_log"
DEFAULT_CMD_TIMEOUT = 25.0
DEFAULT_TAIL_LINES = 80
DEFAULT_SUMMARY_CHARS = 3000

_SAFE_SLUG_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ACTION_URL_RE = re.compile(
    r"^https?://([^/]+)/([^/]+)/([^/]+)/actions/runs/(\d+)(?:/jobs/(\d+))?",
    re.IGNORECASE,
)
_RFC3339_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_STEP_START_RE = re.compile(r"(?:⭐\s*Run\s+|::group::)(.+?)\s*$")
_STEP_SUCCESS_RE = re.compile(r"✅\s*Success\s*-\s*(.+?)\s*$")
_STEP_FAIL_RE = re.compile(r"❌\s*Failure\s*-\s*(.+?)\s*$")
_EXITCODE_RE = re.compile(r"exitcode\s+'(-?\d+)'|exit\s+code\s+(-?\d+)|exited\s+with\s+(?:code\s+)?(-?\d+)", re.IGNORECASE)
_POST_STEP_RE = re.compile(r"⭐\s*Run\s+Post\s+", re.IGNORECASE)
_PASSED_TEST_LINE_RE = re.compile(r"\bPASSED\s+\S+::")
_CONTEXT_EVENT_SUFFIX_RE = re.compile(r"\s*\([^()]+\)\s*$")

_HIGHLIGHT_PATTERNS = (
    re.compile(r"^FAILED\s+\S+"),
    re.compile(r"^ERROR\s+\S+"),
    re.compile(r"^E\s{3,}\S+"),
    re.compile(r"^(?:AssertionError|RuntimeError|ValueError|TypeError|KeyError|ImportError|ModuleNotFoundError|FileNotFoundError|PermissionError|OSError|subprocess\.TimeoutExpired|TimeoutError)\b"),
    re.compile(r"^=+\s+.*failed.*\s+=+$", re.IGNORECASE),
    re.compile(r"^---\s+FAIL:\s+"),
    re.compile(r"^FAIL\s+\S+"),
    re.compile(r"\berror\s+TS\d+:", re.IGNORECASE),
    re.compile(r"^fatal:\s*\[", re.IGNORECASE),
    re.compile(r"^(?:ERROR|FATAL|CRIT|CRITICAL)[:\s]"),
    re.compile(r"timed?\s*out\s+after\s+\d+", re.IGNORECASE),
    re.compile(r"(?:OOMKilled|Cannot\s+connect\s+to\s+the\s+Docker|manifest\s+unknown|unauthorized|denied|connection\s+refused|no\s+space\s+left\s+on\s+device)", re.IGNORECASE),
    re.compile(r"exitcode\s+'[^0]'", re.IGNORECASE),
    re.compile(r"❌\s*Failure\s*-"),
)

_FAILED_TASK_STATUSES = frozenset({"failure", "error", "cancelled", "timed_out", "timeout"})


def _default_exit_code_for_status(status: str | None) -> int | None:
    normalized = str(status or "").strip().lower()
    return 1 if normalized in _FAILED_TASK_STATUSES else None

CommandRunner = Callable[[list[str], bytes | None, float], tuple[int, bytes, bytes]]


def _default_cmd_runner(
    argv: list[str],
    stdin_bytes: bytes | None = None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(
        argv,
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _env_str(name: str, default: str) -> str:
    val = os.environ.get(name, "").strip()
    return val or default


def _env_runner_deployments() -> tuple[str, ...]:
    raw = os.environ.get("FACTORY_FORGEJO_RUNNER_DEPLOYMENTS", "").strip()
    if not raw:
        return DEFAULT_RUNNER_DEPLOYMENTS
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or DEFAULT_RUNNER_DEPLOYMENTS


def validate_repo_slug(repo_slug: str) -> tuple[str, str]:
    """Validate and split 'owner/repo' strictly to prevent path traversal."""
    cleaned = repo_slug.strip().strip("/")
    parts = cleaned.split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid Forgejo repo slug {repo_slug!r}: expected 'owner/repo'.")
    owner, repo = parts
    for label, part in (("owner", owner), ("repo", repo)):
        if part in ("", ".", "..") or not _SAFE_SLUG_PART_RE.match(part):
            raise ValueError(f"Unsafe Forgejo {label} name: {part!r}.")
    return owner, repo


def build_actions_log_paths(
    repo_slug: str,
    task_id: int,
    *,
    log_root: str = DEFAULT_ACTIONS_LOG_ROOT,
) -> tuple[str, str]:
    """Return validated (compressed_zst_path, uncompressed_log_path) inside Forgejo data."""
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        raise ValueError(f"Invalid Forgejo actions task_id: {task_id!r}.")
    owner, repo = validate_repo_slug(repo_slug)
    bucket = f"{task_id % 256:02x}"
    base = f"{log_root.rstrip('/')}/{owner.lower()}/{repo.lower()}/{bucket}/{task_id}"
    return f"{base}.log.zst", f"{base}.log"


def parse_action_url(url: str) -> dict[str, Any] | None:
    """Parse Forgejo Actions run/job URL into api_base, repo_slug, run_number, job_index."""
    m = _ACTION_URL_RE.match(url.strip())
    if not m:
        return None
    host, owner, repo, run_s, job_s = m.groups()
    validate_repo_slug(f"{owner}/{repo}")
    parsed = urllib.parse.urlparse(url.strip())
    scheme = parsed.scheme or "https"
    return {
        "api_base": f"{scheme}://{host}/api/v1",
        "repo_slug": f"{owner}/{repo}",
        "run_number": int(run_s),
        "job_index": int(job_s) if job_s is not None else None,
    }


def extract_job_name_from_context(context: str) -> str:
    """Extract job name from Forgejo commit status context like 'ci / python-tests (pull_request)'."""
    text = _CONTEXT_EVENT_SUFFIX_RE.sub("", context.strip()).strip()
    if " / " in text:
        return text.rsplit(" / ", 1)[-1].strip()
    return text


def _bytes_runner_to_kubectl_runner(
    cmd_runner: CommandRunner,
    *,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def _adapted(
        args: list[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = timeout,
    ) -> subprocess.CompletedProcess[str]:
        argv = ["kubectl", *args]
        rc, out_b, err_b = cmd_runner(argv, None, timeout)
        return subprocess.CompletedProcess(
            args=argv,
            returncode=rc,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
        )

    return _adapted


def _resolve_bridge_client(
    *,
    bridge_client: CIBridgeClient | None = None,
    kubeconfig_path: Path | str | None = None,
    kube_context: str | None = None,
    cmd_runner: CommandRunner | None = None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> CIBridgeClient:
    if bridge_client is not None:
        return bridge_client
    adapted = (
        _bytes_runner_to_kubectl_runner(cmd_runner, timeout=timeout)
        if cmd_runner is not None and cmd_runner is not _default_cmd_runner
        else None
    )
    return CIBridgeClient(
        kubeconfig_path=kubeconfig_path,
        context_name=kube_context,
        cmd_runner=adapted,
    )


def fetch_task_summary_from_ci_bridge(
    repo_slug: str,
    task_id: int,
    *,
    tail_lines: int = DEFAULT_TAIL_LINES,
    task_status: str | None = None,
    bridge_client: CIBridgeClient | None = None,
    kubeconfig_path: Path | str | None = None,
    kube_context: str | None = None,
    cmd_runner: CommandRunner | None = None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Fetch a redacted structured task summary from `ci-event-bridge`.

    Returns ``(summary_dict, source_ref, error_detail)``.
    """
    owner, repo = validate_repo_slug(repo_slug)
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        raise ValueError(f"Invalid Forgejo actions task_id: {task_id!r}.")
    client = _resolve_bridge_client(
        bridge_client=bridge_client,
        kubeconfig_path=kubeconfig_path,
        kube_context=kube_context,
        cmd_runner=cmd_runner,
        timeout=timeout,
    )
    source_ref = f"ci-event-bridge:/v1/repos/{owner}/{repo}/tasks/{task_id}/summary"
    try:
        payload = client.get_task_summary(f"{owner}/{repo}", task_id, tail=tail_lines)
    except CIBridgeError as exc:
        return None, source_ref, redact_secrets(str(exc))
    except Exception as exc:
        return None, source_ref, f"ci-event-bridge summary error: {redact_secrets(str(exc))}"

    failed_step_raw = payload.get("failed_step")
    highlights = [redact_secrets(str(h)) for h in (payload.get("highlights") or []) if str(h).strip()]
    tail_text = redact_secrets(str(payload.get("tail") or ""))
    summary_text = redact_secrets(str(payload.get("summary_text") or ""))
    effective_status = (
        task_status
        if (task_status is not None and str(task_status).strip())
        else payload.get("status")
    )
    raw_exit = payload.get("exit_code")
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
        exit_code: int | None = int(raw_exit)
    else:
        exit_code = _default_exit_code_for_status(
            str(effective_status) if effective_status is not None else None
        )
    raw_total = payload.get("total_lines")
    total_lines = int(raw_total) if isinstance(raw_total, int) and not isinstance(raw_total, bool) else len(tail_text.splitlines())

    diag: dict[str, Any] = {
        "total_lines": total_lines,
        "exit_code": exit_code,
        "failed_step": redact_secrets(str(failed_step_raw)) if failed_step_raw else None,
        "highlights": highlights,
        "tail": tail_text,
        "summary_text": summary_text,
        "truncated": bool(payload.get("truncated", False)),
    }
    return diag, source_ref, None


def fetch_task_log_from_ci_bridge(
    repo_slug: str,
    task_id: int,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    bridge_client: CIBridgeClient | None = None,
    kubeconfig_path: Path | str | None = None,
    kube_context: str | None = None,
    cmd_runner: CommandRunner | None = None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> tuple[str | None, str | None, str | None]:
    """Fetch bounded redacted raw task log text from `ci-event-bridge`.

    Returns ``(log_text, source_ref, error_detail)``.
    """
    owner, repo = validate_repo_slug(repo_slug)
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        raise ValueError(f"Invalid Forgejo actions task_id: {task_id!r}.")
    client = _resolve_bridge_client(
        bridge_client=bridge_client,
        kubeconfig_path=kubeconfig_path,
        kube_context=kube_context,
        cmd_runner=cmd_runner,
        timeout=timeout,
    )
    source_ref = f"ci-event-bridge:/v1/repos/{owner}/{repo}/tasks/{task_id}/log"
    try:
        payload = client.get_task_log(f"{owner}/{repo}", task_id, max_bytes=max_bytes)
    except CIBridgeError as exc:
        return None, source_ref, redact_secrets(str(exc))
    except Exception as exc:
        return None, source_ref, f"ci-event-bridge log error: {redact_secrets(str(exc))}"

    log_text = payload.get("log")
    if log_text is None:
        return None, source_ref, "ci-event-bridge response missing 'log' field"
    return redact_secrets(str(log_text)), source_ref, None


def fetch_runner_pod_logs(
    *,
    repo_slug: str | None = None,
    task_ids: list[int] | None = None,
    job_names: list[str] | None = None,
    since: str = "60m",
    tail: int = 400,
    kube_context: str | None = None,
    runners_namespace: str | None = None,
    deployments: tuple[str, ...] | None = None,
    cmd_runner: CommandRunner = _default_cmd_runner,
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> list[str]:
    """Fetch filtered diagnostic lines from forgejo-runners pods."""
    ctx = kube_context or _env_str("FACTORY_FORGEJO_KUBE_CONTEXT", DEFAULT_KUBE_CONTEXT)
    ns = runners_namespace or _env_str("FACTORY_FORGEJO_RUNNERS_NAMESPACE", DEFAULT_RUNNERS_NAMESPACE)
    deps = deployments or _env_runner_deployments()

    needles: list[str] = []
    if repo_slug:
        needles.append(repo_slug.lower())
    for tid in task_ids or []:
        needles.append(f"task {tid}")
        needles.append(f"task_id={tid}")
    for jn in job_names or []:
        if jn.strip():
            needles.append(jn.strip().lower())

    matched: list[str] = []
    for dep in deps:
        argv = [
            "kubectl",
            "--context",
            ctx,
            "-n",
            ns,
            "logs",
            dep,
            "-c",
            "runner",
            f"--since={since}",
            f"--tail={max(10, int(tail))}",
        ]
        try:
            rc, stdout, _stderr = cmd_runner(argv, None, timeout)
        except Exception:
            continue
        if rc != 0 or not stdout:
            continue
        text = redact_secrets(stdout.decode("utf-8", errors="replace"))
        label = dep.split("/", 1)[-1]
        for raw_line in text.splitlines():
            low = raw_line.lower()
            is_match = any(n in low for n in needles) if needles else True
            is_err = "level=error" in low or "level=warning" in low
            if is_match or (not needles and is_err):
                matched.append(f"[{label}] {raw_line.strip()}")
    return matched[-80:]


def _clean_log_line(raw: str) -> str:
    line = _ANSI_RE.sub("", raw.rstrip("\r\n"))
    return _RFC3339_PREFIX_RE.sub("", line)


def extract_ci_failure_summary(
    raw_log: str,
    *,
    tail_lines: int = DEFAULT_TAIL_LINES,
    max_summary_chars: int = DEFAULT_SUMMARY_CHARS,
    task_status: str | None = None,
) -> dict[str, Any]:
    """Normalize a Forgejo Actions job log into structured failure diagnostics."""
    cleaned_lines = [_clean_log_line(ln) for ln in raw_log.splitlines()]
    total_lines = len(cleaned_lines)
    normalized_status = str(task_status or "").strip().lower()

    current_step = ""
    failed_step = ""
    exit_code: int | None = None
    saw_zero_exit = False
    failure_cutoff_idx = total_lines

    for idx, line in enumerate(cleaned_lines):
        m_step = _STEP_START_RE.search(line)
        if m_step:
            step_name = m_step.group(1).strip()
            if _POST_STEP_RE.search(line) and (exit_code is not None or failed_step):
                failure_cutoff_idx = min(failure_cutoff_idx, idx)
            else:
                current_step = step_name
        m_ok = _STEP_SUCCESS_RE.search(line)
        if m_ok and current_step and m_ok.group(1).strip() == current_step:
            current_step = ""
        m_fail = _STEP_FAIL_RE.search(line)
        if m_fail:
            failed_step = m_fail.group(1).strip() or current_step
            failure_cutoff_idx = min(failure_cutoff_idx, idx + 1)
        m_exit = _EXITCODE_RE.search(line)
        if m_exit:
            code_str = next((g for g in m_exit.groups() if g is not None), None)
            if code_str is not None:
                code_val = int(code_str)
                if code_val == 0:
                    saw_zero_exit = True
                elif normalized_status != "success":
                    exit_code = code_val
                    if not failed_step and current_step:
                        failed_step = current_step
                    failure_cutoff_idx = min(failure_cutoff_idx, idx + 1)

    focus_lines = cleaned_lines[:failure_cutoff_idx] if failure_cutoff_idx > 0 else cleaned_lines

    highlights: list[str] = []
    seen_highlights: set[str] = set()
    in_short_summary = False
    for line in focus_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if "short test summary info" in stripped.lower():
            in_short_summary = True
            if stripped not in seen_highlights:
                highlights.append(stripped)
                seen_highlights.add(stripped)
            continue
        if in_short_summary:
            if stripped.startswith("⚙️") or stripped.startswith("⭐"):
                in_short_summary = False
            else:
                if stripped not in seen_highlights:
                    highlights.append(stripped)
                    seen_highlights.add(stripped)
                continue
        if _PASSED_TEST_LINE_RE.search(stripped):
            continue
        if any(pat.search(stripped) for pat in _HIGHLIGHT_PATTERNS):
            if stripped not in seen_highlights:
                highlights.append(stripped)
                seen_highlights.add(stripped)

    highlights = highlights[-40:]
    tail_slice = [ln for ln in focus_lines[-max(1, tail_lines):]]
    tail_text = "\n".join(tail_slice).strip()

    parts: list[str] = []
    if failed_step:
        parts.append(f"Failed step: {failed_step}")
    if exit_code is not None:
        parts.append(f"Exit code: {exit_code}")
    if highlights:
        parts.append("Key failure lines:\n" + "\n".join(highlights[:25]))
    if tail_text and (not highlights or len("\n".join(parts)) < max_summary_chars // 2):
        parts.append("Log tail:\n" + tail_text)

    summary_text = "\n\n".join(parts).strip()
    if len(summary_text) > max_summary_chars:
        summary_text = summary_text[: max_summary_chars - 3].rstrip() + "..."

    if normalized_status == "success":
        resolved_exit_code: int | None = 0 if saw_zero_exit else None
    elif exit_code is not None:
        resolved_exit_code = exit_code
    elif normalized_status in _FAILED_TASK_STATUSES:
        resolved_exit_code = 1
    elif saw_zero_exit and not failed_step:
        resolved_exit_code = 0
    elif failed_step:
        resolved_exit_code = 1
    else:
        resolved_exit_code = None

    return {
        "total_lines": total_lines,
        "exit_code": resolved_exit_code,
        "failed_step": failed_step or current_step or None,
        "highlights": highlights,
        "tail": tail_text,
        "summary_text": summary_text,
    }


def resolve_matching_tasks(
    client: ForgejoClient,
    repo_slug: str,
    *,
    commit_sha: str | None = None,
    run_number: int | None = None,
    task_id: int | None = None,
    job_names: list[str] | None = None,
    include_all_statuses: bool = False,
    max_pages: int = 4,
    per_page: int = 50,
) -> list[dict[str, Any]]:
    """Query Forgejo /actions/tasks (paginated with page>=1) and return matching tasks."""
    want_sha = (commit_sha or "").strip().lower()
    want_jobs = {j.strip().lower() for j in (job_names or []) if j and j.strip()}

    matches: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for page in range(1, max(1, max_pages) + 1):
        rows = client.list_action_tasks(repo_slug, limit=per_page, page=page)
        if not rows:
            break
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            raw_id = row.get("id")
            try:
                tid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if tid in seen_ids:
                continue

            if task_id is not None and tid != task_id:
                continue

            row_run = row.get("run_number")
            if run_number is not None:
                try:
                    if int(row_run) != run_number:
                        continue
                except (TypeError, ValueError):
                    continue

            row_sha = str(row.get("head_sha") or row.get("commit_sha") or "").strip().lower()
            if want_sha and not (row_sha == want_sha or row_sha.startswith(want_sha) or want_sha.startswith(row_sha)):
                continue

            row_name = str(row.get("name") or "").strip()
            if want_jobs and row_name.lower() not in want_jobs:
                continue

            row_status = str(row.get("status") or "").strip().lower()
            if not include_all_statuses and task_id is None and row_status not in _FAILED_TASK_STATUSES:
                continue

            seen_ids.add(tid)
            matches.append(dict(row))

        if task_id is not None and matches:
            break
        if len(rows) < per_page:
            break
        # Stop scanning older history once we already found matches on this page.
        if matches and (want_sha or run_number is not None):
            break

    return matches


def _safe_filename_token(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("_")
    return cleaned[:64] or "job"


def collect_ci_failure_report(
    *,
    repo_slug: str,
    client: ForgejoClient | None = None,
    api_base: str | None = None,
    commit_sha: str | None = None,
    run_number: int | None = None,
    task_id: int | None = None,
    failed_checks: list[str] | None = None,
    check_urls: Mapping[str, str] | None = None,
    pr_number: int | None = None,
    pr_url: str | None = None,
    include_all_statuses: bool = False,
    include_runner_logs: bool = False,
    include_full_log: bool = False,
    allow_runner_fallback: bool = True,
    output_dir: Path | None = None,
    report_filename: str = "ci_failure.json",
    logs_subdir: str = "ci_logs",
    tail_lines: int = DEFAULT_TAIL_LINES,
    cmd_runner: CommandRunner = _default_cmd_runner,
    kube_context: str | None = None,
    bridge_client: CIBridgeClient | None = None,
    ci_reader_kubeconfig: Path | str | None = None,
    ci_reader_context: str | None = None,
) -> dict[str, Any]:
    """Resolve failed Forgejo Actions tasks, fetch logs via ci-event-bridge, and optionally persist."""
    validate_repo_slug(repo_slug)

    inferred_run = run_number
    inferred_api = api_base
    if check_urls:
        for url in check_urls.values():
            parsed = parse_action_url(str(url))
            if parsed:
                if inferred_run is None:
                    inferred_run = parsed["run_number"]
                if not inferred_api:
                    inferred_api = parsed["api_base"]
                break

    derived_jobs = [extract_job_name_from_context(c) for c in (failed_checks or []) if c]
    derived_jobs = [j for j in derived_jobs if j and j != "combined_status"]

    tasks: list[dict[str, Any]] = []
    api_error: str | None = None

    if task_id is not None and client is None and not inferred_api:
        tasks = [
            {
                "id": task_id,
                "run_number": inferred_run,
                "name": derived_jobs[0] if derived_jobs else f"task-{task_id}",
                "status": "failure",
                "head_sha": commit_sha or "",
                "url": "",
            }
        ]
    else:
        resolved_client = client
        if resolved_client is None:
            base_url = (inferred_api or os.environ.get("FORGEJO_API") or "https://git.butakov.su/api/v1").strip()
            try:
                resolved_client = ForgejoClient(base_url, load_forgejo_token())
            except Exception as exc:
                api_error = str(exc)

        if resolved_client is not None:
            try:
                tasks = resolve_matching_tasks(
                    resolved_client,
                    repo_slug,
                    commit_sha=commit_sha,
                    run_number=inferred_run,
                    task_id=task_id,
                    job_names=derived_jobs or None,
                    include_all_statuses=include_all_statuses,
                )
                # Retry without job-name filter if context-to-job mapping differed.
                if not tasks and derived_jobs:
                    tasks = resolve_matching_tasks(
                        resolved_client,
                        repo_slug,
                        commit_sha=commit_sha,
                        run_number=inferred_run,
                        task_id=task_id,
                        job_names=None,
                        include_all_statuses=include_all_statuses,
                    )
            except Exception as exc:
                api_error = str(exc)
        if not tasks and task_id is not None:
            tasks = [
                {
                    "id": task_id,
                    "run_number": inferred_run,
                    "name": derived_jobs[0] if derived_jobs else f"task-{task_id}",
                    "status": "failure",
                    "head_sha": commit_sha or "",
                    "url": "",
                }
            ]

    logs_dir: Path | None = None
    if output_dir is not None:
        logs_dir = (output_dir / logs_subdir) if logs_subdir else output_dir
        logs_dir.mkdir(parents=True, exist_ok=True)

    task_reports: list[dict[str, Any]] = []
    fetch_errors: list[str] = []
    any_log_fetched = False
    need_full_log = bool(logs_dir is not None or include_full_log)

    for row in tasks:
        tid = int(row["id"])
        rnum = row.get("run_number")
        jname = str(row.get("name") or f"task-{tid}")
        status = str(row.get("status") or "unknown")
        url = str(row.get("url") or "")
        head_sha = str(row.get("head_sha") or commit_sha or "")

        diag, summary_ref, sum_err = fetch_task_summary_from_ci_bridge(
            repo_slug,
            tid,
            tail_lines=tail_lines,
            task_status=status,
            bridge_client=bridge_client,
            kubeconfig_path=ci_reader_kubeconfig,
            kube_context=ci_reader_context,
            cmd_runner=cmd_runner,
        )
        raw_log: str | None = None
        log_ref: str | None = None
        log_err: str | None = None
        if need_full_log:
            raw_log, log_ref, log_err = fetch_task_log_from_ci_bridge(
                repo_slug,
                tid,
                bridge_client=bridge_client,
                kubeconfig_path=ci_reader_kubeconfig,
                kube_context=ci_reader_context,
                cmd_runner=cmd_runner,
            )

        err = sum_err if diag is None else None
        remote_path = summary_ref if diag is not None else (log_ref if raw_log is not None else summary_ref)
        saved_log_path: str | None = None
        task_available = diag is not None or raw_log is not None

        if task_available:
            any_log_fetched = True
            if diag is None and raw_log is not None:
                diag = extract_ci_failure_summary(raw_log, tail_lines=tail_lines, task_status=status)
            assert diag is not None
            if logs_dir is not None:
                fname = f"run-{rnum or 'x'}-task-{tid}-{_safe_filename_token(jname)}.log"
                lpath = logs_dir / fname
                log_body = raw_log if raw_log is not None else str(diag.get("tail") or diag.get("summary_text") or "")
                lpath.write_text(redact_secrets(log_body), encoding="utf-8")
                saved_log_path = str(lpath)
        else:
            combined_err = sum_err or log_err
            if combined_err:
                fetch_errors.append(f"task {tid} ({jname}): {combined_err}")
                err = combined_err
            diag = {
                "total_lines": 0,
                "exit_code": _default_exit_code_for_status(status),
                "failed_step": None,
                "highlights": [],
                "tail": "",
                "summary_text": "",
            }

        task_entry: dict[str, Any] = {
            "task_id": tid,
            "run_number": rnum,
            "job_name": jname,
            "status": status,
            "head_sha": head_sha,
            "url": url,
            "remote_log_path": remote_path,
            "log_path": saved_log_path,
            "log_available": task_available,
            "log_error": err,
            "exit_code": diag["exit_code"],
            "failed_step": diag["failed_step"],
            "total_lines": diag["total_lines"],
            "highlights": diag["highlights"],
            "tail": diag["tail"],
            "summary_text": diag["summary_text"],
        }
        if include_full_log and raw_log is not None:
            task_entry["full_log"] = raw_log
        task_reports.append(task_entry)

    runner_lines: list[str] = []
    if include_runner_logs or (allow_runner_fallback and not any_log_fetched):
        runner_lines = fetch_runner_pod_logs(
            repo_slug=repo_slug,
            task_ids=[t["task_id"] for t in task_reports],
            job_names=[t["job_name"] for t in task_reports] or derived_jobs,
            kube_context=kube_context,
            cmd_runner=cmd_runner,
        )

    summary_chunks: list[str] = []
    for item in task_reports:
        if item["summary_text"]:
            exit_part = f", exit={item['exit_code']}" if item.get("exit_code") is not None else ""
            header = f"=== {item['job_name']} (run #{item['run_number']}, task {item['task_id']}{exit_part}) ==="
            summary_chunks.append(f"{header}\n{item['summary_text']}")
    if runner_lines and (not summary_chunks or include_runner_logs):
        summary_chunks.append("=== forgejo-runners pod logs ===\n" + "\n".join(runner_lines[-30:]))

    combined_summary = "\n\n".join(summary_chunks).strip()
    if len(combined_summary) > 4000:
        combined_summary = combined_summary[:3997].rstrip() + "..."

    source = "ci_event_bridge" if any_log_fetched else ("runner_logs" if runner_lines else "unavailable")
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "fetched_at": time.time(),
        "repo_slug": repo_slug,
        "commit_sha": commit_sha or (task_reports[0]["head_sha"] if task_reports else ""),
        "pr_number": pr_number,
        "pr_url": pr_url,
        "source": source,
        "available": bool(any_log_fetched or runner_lines),
        "failed_tasks": task_reports,
        "runner_logs": runner_lines,
        "combined_summary": combined_summary,
        "errors": ([f"api: {api_error}"] if api_error else []) + fetch_errors,
    }

    if output_dir is not None and report_filename:
        report_path = output_dir / report_filename
        write_json(report_path, report)
        report["report_path"] = str(report_path)

    return report


def collect_worktree_ci_failure(
    worktree: str | Path,
    *,
    remote: str = "origin",
    client: ForgejoClient | None = None,
    include_runner_logs: bool = False,
    include_full_log: bool = False,
    tail_lines: int = DEFAULT_TAIL_LINES,
    cmd_runner: CommandRunner = _default_cmd_runner,
    bridge_client: CIBridgeClient | None = None,
    ci_reader_kubeconfig: Path | str | None = None,
    ci_reader_context: str | None = None,
) -> dict[str, Any]:
    """Collect CI failure logs for a factory worktree using .factory/delivery.json and git remote."""
    wt = Path(worktree).resolve()
    fdir = wt / FACTORY_DIR_NAME
    delivery = read_json(fdir / "delivery.json") or {}
    remote_proc = _git(wt, "remote", "get-url", str(delivery.get("remote") or remote))
    if remote_proc.returncode != 0 or not remote_proc.stdout.strip():
        raise RuntimeError(f"Cannot resolve git remote URL in {wt}.")
    api_base, repo_slug = parse_forgejo_remote(remote_proc.stdout.strip())
    commit_sha = str(delivery.get("source_sha") or delivery.get("commit_sha") or "").strip()
    if not commit_sha:
        commit_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    failed_checks = [str(c) for c in (delivery.get("failed_checks") or []) if str(c).strip()]
    check_urls = delivery.get("failed_check_urls") if isinstance(delivery.get("failed_check_urls"), Mapping) else None
    pr_num_raw = delivery.get("pr_number")
    pr_number = int(pr_num_raw) if isinstance(pr_num_raw, int) else None
    pr_url = str(delivery.get("pr_url") or "") or None
    return collect_ci_failure_report(
        repo_slug=repo_slug,
        client=client,
        api_base=api_base,
        commit_sha=commit_sha or None,
        failed_checks=failed_checks or None,
        check_urls=check_urls,
        pr_number=pr_number,
        pr_url=pr_url,
        include_runner_logs=include_runner_logs,
        include_full_log=include_full_log,
        output_dir=fdir,
        tail_lines=tail_lines,
        cmd_runner=cmd_runner,
        bridge_client=bridge_client,
        ci_reader_kubeconfig=ci_reader_kubeconfig,
        ci_reader_context=ci_reader_context,
    )


def format_ci_failure_report(report: Mapping[str, Any], *, full: bool = False) -> str:
    """Render a human/agent-readable summary of a CI failure report."""
    lines: list[str] = [
        f"Repo: {report.get('repo_slug') or '?'} | SHA: {(report.get('commit_sha') or '?')[:12]} | Source: {report.get('source') or 'unavailable'}"
    ]
    if report.get("report_path"):
        lines.append(f"Report: {report['report_path']}")
    tasks = list(report.get("failed_tasks") or [])
    if not tasks:
        lines.append("No matching Forgejo Actions tasks found.")
    for item in tasks:
        lines.append("")
        exit_part = f", exit={item.get('exit_code')}" if item.get("exit_code") is not None else ""
        lines.append(
            f"=== {item.get('job_name')} (run #{item.get('run_number')}, task {item.get('task_id')}, "
            f"status={item.get('status')}{exit_part}) ==="
        )
        if item.get("url"):
            lines.append(f"URL: {item['url']}")
        if item.get("log_path"):
            lines.append(f"Saved log: {item['log_path']}")
        if full and item.get("full_log"):
            lines.append(str(item["full_log"]))
        elif full and item.get("log_path") and Path(str(item["log_path"])).is_file():
            lines.append(Path(str(item["log_path"])).read_text(encoding="utf-8", errors="replace"))
        elif full and item.get("tail"):
            lines.append(str(item["tail"]))
        elif item.get("summary_text"):
            lines.append(str(item["summary_text"]))
        elif item.get("log_error"):
            lines.append(f"Log error: {item['log_error']}")
    runner_logs = list(report.get("runner_logs") or [])
    if runner_logs:
        lines.append("")
        lines.append("=== forgejo-runners pod logs ===")
        lines.extend(str(x) for x in runner_logs[-40:])
    errors = list(report.get("errors") or [])
    if errors and not report.get("available"):
        lines.append("")
        lines.append("Errors: " + "; ".join(str(e) for e in errors))
    return "\n".join(lines).strip() + "\n"
