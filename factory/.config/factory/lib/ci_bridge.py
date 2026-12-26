"""Fail-closed client and reactive waiter for Forgejo `ci-event-bridge`.

All requests go through ``kube-apiserver`` ``services/proxy`` using a
dedicated, short-lived, ``0600`` ``bay-ci-reader.kubeconfig`` minted for
``ServiceAccount/forgejo/factory-ci-reader`` (GET-only RBAC). This module never
falls back to ``~/.kube/config`` and never runs ``kubectl exec``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .alert_reader_kubeconfig import (
    DEFAULT_CI_BRIDGE_SERVICE,
    DEFAULT_CI_READER_CLUSTER,
    DEFAULT_CI_READER_NAMESPACE,
    default_ci_reader_context,
    default_ci_reader_kubeconfig_path,
    inspect_kubeconfig_token_expiry,
)

MAX_BRIDGE_WAIT_SECONDS = 45
DEFAULT_BRIDGE_WAIT_SECONDS = 45
DEFAULT_BRIDGE_REQUEST_TIMEOUT = 10
WAIT_BRIDGE_REQUEST_TIMEOUT = 55
DEFAULT_SUMMARY_TAIL = 80
MAX_SUMMARY_TAIL = 500
DEFAULT_LOG_MAX_BYTES = 262144
MAX_LOG_MAX_BYTES = 1048576

_SAFE_SLUG_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

SECRET_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED PRIVATE KEY]",
    ),
    (
        re.compile(r"(?i)(Authorization\s*:\s*(?:Bearer|Basic|token)\s+)([^\s\"'`,;]+)"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY|WEBHOOK_SECRET)\s*[=:]\s*[\"']?)(?!\[REDACTED\b)([^\s\"'`,;]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(https?://[^/\s:@]+:)([^/\s@]+)(@)"),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(r"\bAGE-SECRET-KEY-1[0-9A-Z]{20,}\b"),
        "[REDACTED_AGE_KEY]",
    ),
    (
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_API_KEY]",
    ),
)

_AUTH_ERR_RE = re.compile(
    r"(?i)\b(?:unauthorized|forbidden|http\s*401|http\s*403|token\s+(?:expired|invalid)|cannot\s+get\s+services/proxy|not\s+logged\s+in)\b"
)
_BRIDGE_FS_FORBIDDEN_CODES = frozenset(
    {"symlink_rejected", "path_escape_rejected", "not_regular_file"}
)
_BRIDGE_NOT_FOUND_CODES = frozenset({"not_found", "log_not_found"})


def redact_secrets(text: str) -> str:
    """Defense-in-depth masking of credential strings in logs and summaries."""
    out = str(text)
    for pattern, repl in SECRET_REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class CIBridgeError(RuntimeError):
    """Base error for ci-event-bridge client failures."""


class CIBridgeAuthError(CIBridgeError):
    """Fail-closed authentication or kubeconfig boundary error."""


class CIBridgeNotFoundError(CIBridgeError):
    """Requested task log or resource was not found on ci-event-bridge."""


def _validate_ident(value: str, label: str) -> str:
    clean = str(value or "").strip()
    if not clean or clean in (".", "..") or not _SAFE_SLUG_PART_RE.match(clean):
        raise ValueError(f"Invalid {label}: {value!r}")
    return clean


def _validate_service(service: str) -> str:
    clean = str(service or "").strip()
    if not clean or not _SAFE_SERVICE_RE.match(clean):
        raise ValueError(f"Invalid ci-event-bridge service: {service!r}")
    return clean


def validate_repo_slug(repo_slug: str) -> tuple[str, str]:
    cleaned = str(repo_slug or "").strip().strip("/")
    parts = cleaned.split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid Forgejo repo slug {repo_slug!r}: expected 'owner/repo'.")
    owner = _validate_ident(parts[0], "owner")
    repo = _validate_ident(parts[1], "repo")
    return owner, repo


def validate_sha(sha: str) -> str:
    clean = str(sha or "").strip()
    if not _SHA_RE.match(clean):
        raise ValueError(f"Invalid commit SHA {sha!r}: expected 7..64 hex characters.")
    return clean.lower()


def validate_task_id(task_id: int) -> int:
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        raise ValueError(f"Invalid Forgejo actions task_id: {task_id!r}.")
    return task_id


def resolve_ci_reader_auth(
    *,
    kubeconfig_path: Path | str | None = None,
    context_name: str | None = None,
    namespace: str | None = None,
    ci_bridge_service: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Resolve and fail-closed validate `bay-ci-reader.kubeconfig` credentials."""
    raw_kc = (
        str(kubeconfig_path).strip()
        if kubeconfig_path is not None and str(kubeconfig_path).strip()
        else os.environ.get("FACTORY_CI_READER_KUBECONFIG", "").strip()
    )
    kc_path = (
        Path(raw_kc).expanduser()
        if raw_kc
        else default_ci_reader_kubeconfig_path(DEFAULT_CI_READER_CLUSTER)
    )
    raw_ctx = (
        str(context_name).strip()
        if context_name is not None and str(context_name).strip()
        else os.environ.get("FACTORY_CI_READER_CONTEXT", "").strip()
    )
    try:
        ctx = _validate_ident(
            raw_ctx or default_ci_reader_context(DEFAULT_CI_READER_CLUSTER),
            "context_name",
        )
        ns = _validate_ident(
            str(namespace or os.environ.get("FACTORY_CI_BRIDGE_NAMESPACE", "")).strip()
            or DEFAULT_CI_READER_NAMESPACE,
            "namespace",
        )
        svc = _validate_service(
            str(ci_bridge_service or os.environ.get("FACTORY_CI_BRIDGE_SERVICE", "")).strip()
            or DEFAULT_CI_BRIDGE_SERVICE
        )
    except ValueError as exc:
        raise CIBridgeAuthError(str(exc)) from exc

    info = inspect_kubeconfig_token_expiry(kc_path, context=ctx, now=now)
    err = info.get("error")
    if err is not None:
        raise CIBridgeAuthError(f"ci-reader kubeconfig {kc_path} invalid ({err})")
    if not info.get("exists") or not info.get("is_file"):
        raise CIBridgeAuthError(f"ci-reader kubeconfig missing: {kc_path}")
    if info.get("permissions_ok") is not True:
        raise CIBridgeAuthError(
            f"ci-reader kubeconfig {kc_path} must have mode 0600, got {info.get('mode')!r}"
        )
    if info.get("has_token") is not True:
        raise CIBridgeAuthError(f"ci-reader kubeconfig {kc_path} is missing bearer token for context {ctx!r}")
    if info.get("expired") is True:
        raise CIBridgeAuthError(
            f"ci-reader kubeconfig token expired at {info.get('expires_at') or 'unknown'} for context {ctx!r}"
        )

    return {
        "kubeconfig_path": kc_path,
        "context_name": ctx,
        "namespace": ns,
        "service": svc,
        "inspection": info,
    }


def _default_kubectl_runner(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["kubectl", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=dict(env) if env is not None else None,
    )


def _call_kubectl_runner(
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
    args: list[str],
    *,
    env: Mapping[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    if cmd_runner is None:
        return _default_kubectl_runner(args, env=env, timeout=timeout)
    try:
        return cmd_runner(args, env=env, timeout=timeout)
    except TypeError:
        try:
            return cmd_runner(args, env=env)
        except TypeError:
            return cmd_runner(args)


def _extract_json_error(text: str) -> str:
    s = (text or "").strip()
    if not s.startswith("{"):
        return ""
    try:
        parsed = json.loads(s)
    except ValueError:
        return ""
    if isinstance(parsed, dict) and parsed.get("error"):
        return str(parsed["error"]).strip()
    return ""


def _scrub_error(text: str, limit: int = 240) -> str:
    cleaned = redact_secrets((text or "").strip()).splitlines()
    if not cleaned:
        return ""
    return cleaned[-1][:limit]


class CIBridgeClient:
    """GET-only kubectl proxy client for `ci-event-bridge`."""

    def __init__(
        self,
        *,
        kubeconfig_path: Path | str | None = None,
        context_name: str | None = None,
        namespace: str | None = None,
        service: str | None = None,
        cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.kubeconfig_path = kubeconfig_path
        self.context_name = context_name
        self.namespace = namespace
        self.service = service
        self._cmd_runner = cmd_runner
        self._now_fn = now_fn

    def _proxy_get_json(
        self,
        subpath: str,
        *,
        request_timeout_s: int = DEFAULT_BRIDGE_REQUEST_TIMEOUT,
        subprocess_timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        now_val = float(self._now_fn()) if self._now_fn is not None else None
        auth = resolve_ci_reader_auth(
            kubeconfig_path=self.kubeconfig_path,
            context_name=self.context_name,
            namespace=self.namespace,
            ci_bridge_service=self.service,
            now=now_val,
        )
        kc_path: Path = auth["kubeconfig_path"]
        ctx: str = auth["context_name"]
        ns: str = auth["namespace"]
        svc: str = auth["service"]

        req_timeout = max(1, int(request_timeout_s))
        sub_path = subpath if subpath.startswith("/") else f"/{subpath}"
        raw_path = f"/api/v1/namespaces/{ns}/services/{svc}/proxy{sub_path}"
        args = [
            "--kubeconfig",
            str(kc_path),
            "--context",
            ctx,
            f"--request-timeout={req_timeout}s",
            "get",
            "--raw",
            raw_path,
        ]
        isolated_env = {**os.environ, "KUBECONFIG": str(kc_path)}
        try:
            proc = _call_kubectl_runner(
                self._cmd_runner,
                args,
                env=isolated_env,
                timeout=max(float(subprocess_timeout_s), float(req_timeout) + 5.0),
            )
        except subprocess.TimeoutExpired as exc:
            raise CIBridgeError(f"ci-event-bridge request timed out after {req_timeout}s") from exc
        except CIBridgeError:
            raise
        except Exception as exc:
            raise CIBridgeError(f"ci-event-bridge kubectl invocation failed: {redact_secrets(str(exc))}") from exc

        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
        if proc.returncode != 0:
            err_code = _extract_json_error(stdout_text) or _extract_json_error(stderr_text)
            detail = _scrub_error(stderr_text) or _scrub_error(stdout_text) or f"exit {proc.returncode}"
            if err_code in _BRIDGE_NOT_FOUND_CODES or "(NotFound)" in stderr_text or "HTTP 404" in stderr_text or "log_not_found" in detail:
                raise CIBridgeNotFoundError(f"ci-event-bridge not found: {detail}")
            if err_code in _BRIDGE_FS_FORBIDDEN_CODES:
                raise CIBridgeError(f"ci-event-bridge rejected log path ({err_code}): {detail}")
            if _AUTH_ERR_RE.search(stderr_text) or _AUTH_ERR_RE.search(stdout_text):
                raise CIBridgeAuthError(f"ci-event-bridge auth failed: {detail}")
            raise CIBridgeError(f"ci-event-bridge request failed: {detail}")

        try:
            payload = json.loads(stdout_text)
        except ValueError as exc:
            raise CIBridgeError(f"ci-event-bridge returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise CIBridgeError("ci-event-bridge returned non-object JSON payload")

        err_field = payload.get("error")
        if err_field:
            err_str = str(err_field).strip()
            if err_str in _BRIDGE_NOT_FOUND_CODES:
                raise CIBridgeNotFoundError(f"ci-event-bridge not found: {err_str}")
            raise CIBridgeError(f"ci-event-bridge error: {redact_secrets(err_str)}")
        return payload

    def healthz(self) -> dict[str, Any]:
        return self._proxy_get_json(
            "/healthz",
            request_timeout_s=DEFAULT_BRIDGE_REQUEST_TIMEOUT,
            subprocess_timeout_s=20.0,
        )

    def get_status(self, repo_slug: str, sha: str) -> dict[str, Any]:
        owner, repo = validate_repo_slug(repo_slug)
        clean_sha = validate_sha(sha)
        query = urllib.parse.urlencode({"repo": f"{owner}/{repo}", "sha": clean_sha})
        return self._proxy_get_json(
            f"/v1/status?{query}",
            request_timeout_s=DEFAULT_BRIDGE_REQUEST_TIMEOUT,
            subprocess_timeout_s=20.0,
        )

    def wait_chunk(
        self,
        repo_slug: str,
        sha: str,
        *,
        since: int = 0,
        wait_seconds: int = DEFAULT_BRIDGE_WAIT_SECONDS,
    ) -> dict[str, Any]:
        owner, repo = validate_repo_slug(repo_slug)
        clean_sha = validate_sha(sha)
        clamped_wait = max(1, min(MAX_BRIDGE_WAIT_SECONDS, int(wait_seconds)))
        safe_since = max(0, int(since))
        query = urllib.parse.urlencode(
            {
                "repo": f"{owner}/{repo}",
                "sha": clean_sha,
                "since": safe_since,
                "wait_seconds": clamped_wait,
            }
        )
        return self._proxy_get_json(
            f"/v1/wait?{query}",
            request_timeout_s=WAIT_BRIDGE_REQUEST_TIMEOUT,
            subprocess_timeout_s=max(20.0, float(clamped_wait) + 15.0),
        )

    def get_task_summary(
        self,
        repo_slug: str,
        task_id: int,
        *,
        tail: int = DEFAULT_SUMMARY_TAIL,
    ) -> dict[str, Any]:
        owner, repo = validate_repo_slug(repo_slug)
        tid = validate_task_id(task_id)
        clamped_tail = max(1, min(MAX_SUMMARY_TAIL, int(tail)))
        query = urllib.parse.urlencode({"tail": clamped_tail})
        return self._proxy_get_json(
            f"/v1/repos/{owner}/{repo}/tasks/{tid}/summary?{query}",
            request_timeout_s=DEFAULT_BRIDGE_REQUEST_TIMEOUT,
            subprocess_timeout_s=20.0,
        )

    def get_task_log(
        self,
        repo_slug: str,
        task_id: int,
        *,
        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    ) -> dict[str, Any]:
        owner, repo = validate_repo_slug(repo_slug)
        tid = validate_task_id(task_id)
        clamped_bytes = max(1, min(MAX_LOG_MAX_BYTES, int(max_bytes)))
        query = urllib.parse.urlencode({"max_bytes": clamped_bytes})
        return self._proxy_get_json(
            f"/v1/repos/{owner}/{repo}/tasks/{tid}/log?{query}",
            request_timeout_s=DEFAULT_BRIDGE_REQUEST_TIMEOUT,
            subprocess_timeout_s=20.0,
        )


def _extract_scoped_status_map(
    combined: Mapping[str, Any],
    *,
    event_scope: str = "auto",
) -> tuple[dict[str, str], dict[str, str]]:
    all_statuses: dict[str, str] = {}
    urls: dict[str, str] = {}
    for entry in combined.get("statuses") or []:
        if not isinstance(entry, Mapping):
            continue
        ctx = str(entry.get("context") or "").strip()
        if not ctx:
            continue
        all_statuses[ctx] = str(entry.get("status") or "").strip().lower()
        target_url = str(entry.get("target_url") or "").strip()
        if target_url:
            urls[ctx] = target_url

    scope = (event_scope or "auto").strip().lower()
    if scope == "all" or not all_statuses:
        return all_statuses, urls
    pr_only = {k: v for k, v in all_statuses.items() if "(pull_request" in k.lower()}
    push_only = {k: v for k, v in all_statuses.items() if "(push)" in k.lower()}
    if scope == "pr":
        return (pr_only if pr_only else all_statuses), urls
    if scope == "push":
        return (push_only if push_only else all_statuses), urls
    if pr_only:
        return pr_only, urls
    if push_only:
        return push_only, urls
    return all_statuses, urls


def _evaluate_wait_checks(
    combined: Mapping[str, Any],
    expected_checks: Sequence[str] | None,
    *,
    event_scope: str = "auto",
) -> tuple[str, dict[str, str], list[str], list[str], dict[str, str]]:
    all_statuses: dict[str, str] = {}
    urls: dict[str, str] = {}
    for entry in combined.get("statuses") or []:
        if not isinstance(entry, Mapping):
            continue
        ctx = str(entry.get("context") or "").strip()
        if not ctx:
            continue
        all_statuses[ctx] = str(entry.get("status") or "").strip().lower()
        target_url = str(entry.get("target_url") or "").strip()
        if target_url:
            urls[ctx] = target_url

    combined_state = str(combined.get("state") or "").strip().lower()
    req = [str(c).strip() for c in (expected_checks or ()) if str(c).strip()]
    if req:
        evaluated = {ctx: all_statuses.get(ctx, "missing") for ctx in req}
        failed = [ctx for ctx, st in evaluated.items() if st in ("failure", "error")]
        pending = [ctx for ctx, st in evaluated.items() if st not in ("success", "skipped", "failure", "error")]
        if failed:
            return "failed", evaluated, failed, pending, urls
        if pending:
            return "pending", evaluated, failed, pending, urls
        return "success", evaluated, failed, pending, urls

    scoped, urls = _extract_scoped_status_map(combined, event_scope=event_scope)
    if not scoped:
        if combined_state in ("failure", "error"):
            return "failed", {}, ["combined_status"], [], urls
        return "empty", {}, [], [], urls

    failed = [ctx for ctx, st in scoped.items() if st in ("failure", "error")]
    pending = [ctx for ctx, st in scoped.items() if st not in ("success", "skipped", "failure", "error")]
    if failed or combined_state in ("failure", "error"):
        return "failed", scoped, failed or ["combined_status"], pending, urls
    if pending or combined_state == "pending":
        return "pending", scoped, failed, pending or ["combined_status"], urls
    return "success", scoped, failed, pending, urls


def _redact_failure_summary_entry(entry: Mapping[str, Any], *, run_meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
    highlights = [redact_secrets(str(h)) for h in (entry.get("highlights") or []) if str(h).strip()]
    summary_text = redact_secrets(str(entry.get("summary_text") or "").strip())
    failed_step_raw = entry.get("failed_step")
    failed_step = redact_secrets(str(failed_step_raw)) if failed_step_raw else None
    out: dict[str, Any] = {
        "task_id": entry.get("task_id"),
        "failed_step": failed_step,
        "exit_code": entry.get("exit_code"),
        "highlights": highlights,
        "summary_text": summary_text,
        "truncated": bool(entry.get("truncated", False)),
    }
    if run_meta:
        for key in ("workflow_id", "run_number", "title", "html_url", "conclusion"):
            if run_meta.get(key) is not None and key not in out:
                out[key] = run_meta.get(key)
    return out


def _collect_bridge_failure_summaries(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        for entry in run.get("failure_summaries") or []:
            if not isinstance(entry, Mapping):
                continue
            tid = entry.get("task_id")
            if tid is not None and tid in seen_ids:
                continue
            if tid is not None:
                seen_ids.add(tid)
            collected.append(_redact_failure_summary_entry(entry, run_meta=run))
    return collected


def _build_failure_summary_text(
    failure_summaries: Sequence[Mapping[str, Any]],
    failed_checks: Sequence[str],
    combined_report_summary: str = "",
) -> str:
    chunks: list[str] = []
    for item in failure_summaries:
        tid = item.get("task_id")
        header_parts = []
        if item.get("title"):
            header_parts.append(str(item["title"]))
        elif item.get("workflow_id"):
            header_parts.append(str(item["workflow_id"]))
        if tid is not None:
            header_parts.append(f"task {tid}")
        if item.get("exit_code") is not None:
            header_parts.append(f"exit={item['exit_code']}")
        header = f"=== {' | '.join(header_parts) or 'failed job'} ==="
        body = str(item.get("summary_text") or "").strip()
        if not body and item.get("highlights"):
            body = "\n".join(str(h) for h in item["highlights"][:15])
        if body:
            chunks.append(f"{header}\n{body}")
    if not chunks and combined_report_summary.strip():
        chunks.append(redact_secrets(combined_report_summary.strip()))
    if not chunks and failed_checks:
        chunks.append("Failed checks: " + ", ".join(str(c) for c in failed_checks))
    return redact_secrets("\n\n".join(chunks).strip())


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def wait_for_ci(
    repo_slug: str,
    commit_sha: str,
    *,
    timeout: float = 1200.0,
    settle_seconds: float = 15.0,
    expected_checks: Sequence[str] | None = None,
    wait_all: bool = False,
    chunk_seconds: int = DEFAULT_BRIDGE_WAIT_SECONDS,
    fallback_poll_interval: float = 60.0,
    appear_timeout: float = 120.0,
    event_scope: str = "auto",
    bridge_client: CIBridgeClient | None = None,
    forgejo_client: Any = None,
    api_base: str | None = None,
    log_collector: Callable[..., dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait reactively for CI via `ci-event-bridge` chunked long-poll + Forgejo cross-check."""
    owner, repo = validate_repo_slug(repo_slug)
    slug = f"{owner}/{repo}"
    clean_sha = validate_sha(commit_sha)
    req_checks = [str(c).strip() for c in (expected_checks or ()) if str(c).strip()]
    max_chunk = max(1, min(MAX_BRIDGE_WAIT_SECONDS, int(chunk_seconds)))
    poll_interval = max(1.0, float(fallback_poll_interval))
    settle_s = max(0.0, float(settle_seconds))
    timeout_s = max(0.0, float(timeout))
    appear_s = max(0.0, float(appear_timeout))

    start_ts = clock()
    deadline = start_ts + timeout_s
    appear_deadline = start_ts + appear_s

    bridge = bridge_client if bridge_client is not None else CIBridgeClient()
    fj = forgejo_client

    def _get_forgejo_client() -> Any:
        nonlocal fj
        if fj is not None:
            return fj
        from .forgejo_pr import ForgejoClient, load_forgejo_token

        base = (api_base or os.environ.get("FORGEJO_API") or "https://git.butakov.su/api/v1").strip()
        fj = ForgejoClient(base, load_forgejo_token(), sleep_fn=sleep_fn)
        return fj

    bridge_seq = 0
    bridge_state = "pending"
    runs: list[dict[str, Any]] = []
    checks_map: dict[str, str] = {}
    failed_checks: list[str] = []
    pending_checks: list[str] = []
    check_urls: dict[str, str] = {}
    last_forgejo_error = ""
    last_bridge_error = ""

    def _apply_bridge_snap(snap: Mapping[str, Any]) -> None:
        nonlocal bridge_seq, bridge_state, runs
        if not isinstance(snap, Mapping):
            return
        new_seq = _safe_int(snap.get("seq"), bridge_seq)
        if new_seq >= bridge_seq:
            bridge_seq = new_seq
        raw_state = str(snap.get("state") or "").strip().lower()
        if raw_state:
            bridge_state = raw_state
        raw_runs = snap.get("runs")
        if isinstance(raw_runs, list):
            runs = [dict(r) for r in raw_runs if isinstance(r, Mapping)]

    def _poll_forgejo() -> tuple[str, dict[str, str], list[str], list[str], dict[str, str]]:
        nonlocal checks_map, failed_checks, pending_checks, check_urls, last_forgejo_error
        try:
            combined = _get_forgejo_client().get_commit_status(slug, clean_sha)
            last_forgejo_error = ""
        except Exception as exc:
            last_forgejo_error = redact_secrets(str(exc))
            return "error", checks_map, failed_checks, pending_checks, check_urls
        verdict, evaluated, failed, pending, urls = _evaluate_wait_checks(
            combined if isinstance(combined, Mapping) else {},
            req_checks or None,
            event_scope=event_scope,
        )
        checks_map = evaluated
        failed_checks = failed
        pending_checks = pending
        check_urls = urls
        return verdict, evaluated, failed, pending, urls

    def _make_failure_result(final_state: str) -> dict[str, Any]:
        summaries = _collect_bridge_failure_summaries(runs)
        summarized_ids = {s.get("task_id") for s in summaries if s.get("task_id") is not None}
        missing_summary = not summaries
        if not missing_summary:
            for run in runs:
                if str(run.get("conclusion") or "").strip().lower() in ("failure", "error", "timed_out"):
                    for tid in run.get("task_ids") or []:
                        if tid not in summarized_ids:
                            missing_summary = True
                            break
        report_summary = ""
        if missing_summary:
            failed_urls = {c: check_urls[c] for c in failed_checks if c in check_urls}
            try:
                collector = log_collector
                if collector is None:
                    from .forgejo_logs import collect_ci_failure_report

                    collector = collect_ci_failure_report
                report = collector(
                    repo_slug=slug,
                    client=fj,
                    api_base=api_base,
                    commit_sha=clean_sha,
                    failed_checks=failed_checks or None,
                    check_urls=failed_urls or None,
                    bridge_client=bridge,
                    allow_runner_fallback=False,
                )
                if isinstance(report, Mapping):
                    report_summary = str(report.get("combined_summary") or "")
                    for item in report.get("failed_tasks") or []:
                        if not isinstance(item, Mapping):
                            continue
                        tid = item.get("task_id")
                        if tid is not None and tid in summarized_ids:
                            continue
                        if tid is not None:
                            summarized_ids.add(tid)
                        if item.get("summary_text") or item.get("highlights"):
                            summaries.append(_redact_failure_summary_entry(item))
            except Exception:
                pass
        derived_failed = list(failed_checks)
        if not derived_failed:
            for run in runs:
                concl = str(run.get("conclusion") or "").strip().lower()
                if concl in ("failure", "error", "timed_out", "cancelled"):
                    label = str(run.get("title") or run.get("workflow_id") or "").strip()
                    if label and label not in derived_failed:
                        derived_failed.append(label)
        summary_text = _build_failure_summary_text(summaries, derived_failed, report_summary)
        return {
            "state": final_state,
            "green": False,
            "exit_code": 1,
            "repo_slug": slug,
            "commit_sha": clean_sha,
            "bridge_seq": bridge_seq,
            "bridge_state": bridge_state,
            "runs": runs,
            "checks": checks_map,
            "failed_checks": derived_failed,
            "pending_checks": pending_checks,
            "failure_summaries": summaries,
            "summary_text": summary_text,
            "elapsed_seconds": round(max(0.0, clock() - start_ts), 3),
        }

    # Pre-flight bridge status (fail-closed on auth errors).
    try:
        init_snap = bridge.get_status(slug, clean_sha)
        _apply_bridge_snap(init_snap)
    except CIBridgeAuthError as exc:
        return {
            "state": "auth_error",
            "green": False,
            "exit_code": 2,
            "repo_slug": slug,
            "commit_sha": clean_sha,
            "bridge_seq": 0,
            "bridge_state": "unknown",
            "runs": [],
            "checks": {},
            "failed_checks": [],
            "pending_checks": [],
            "failure_summaries": [],
            "summary_text": "",
            "error": redact_secrets(str(exc)),
            "elapsed_seconds": round(max(0.0, clock() - start_ts), 3),
        }
    except CIBridgeError as exc:
        last_bridge_error = redact_secrets(str(exc))

    green_since: float | None = None
    green_snapshot: tuple[tuple[str, ...], int] | None = None
    last_forgejo_poll = clock()
    verdict, _, _, _, _ = _poll_forgejo()

    while True:
        now = clock()
        bridge_failed = bridge_state in ("failure", "cancelled")
        any_failed = bridge_failed or verdict == "failed"
        any_pending = bool(pending_checks) or verdict == "pending" or (
            runs and any(
                str(r.get("conclusion") or "").strip().lower() in ("pending", "queued", "in_progress", "running", "waiting")
                for r in runs
            )
        )

        if any_failed and (not wait_all or not any_pending):
            final_state = "cancelled" if (bridge_state == "cancelled" and verdict != "failed") else "failed"
            return _make_failure_result(final_state)

        if verdict == "success" and not bridge_failed:
            if req_checks or settle_s <= 0.0:
                return {
                    "state": "green",
                    "green": True,
                    "exit_code": 0,
                    "repo_slug": slug,
                    "commit_sha": clean_sha,
                    "bridge_seq": bridge_seq,
                    "bridge_state": bridge_state,
                    "runs": runs,
                    "checks": checks_map,
                    "failed_checks": [],
                    "pending_checks": [],
                    "failure_summaries": [],
                    "summary_text": f"GREEN ({len(checks_map)} check(s) passed)",
                    "elapsed_seconds": round(max(0.0, now - start_ts), 3),
                }
            snap_key = (tuple(sorted(checks_map.keys())), bridge_seq)
            if green_since is None or green_snapshot != snap_key:
                green_since = now
                green_snapshot = snap_key
            elif (now - green_since) >= settle_s:
                return {
                    "state": "green",
                    "green": True,
                    "exit_code": 0,
                    "repo_slug": slug,
                    "commit_sha": clean_sha,
                    "bridge_seq": bridge_seq,
                    "bridge_state": bridge_state,
                    "runs": runs,
                    "checks": checks_map,
                    "failed_checks": [],
                    "pending_checks": [],
                    "failure_summaries": [],
                    "summary_text": f"GREEN ({len(checks_map)} check(s) stable for {int(settle_s)}s)",
                    "elapsed_seconds": round(max(0.0, now - start_ts), 3),
                }
        else:
            green_since = None
            green_snapshot = None

        if now >= deadline:
            if any_failed:
                final_state = "cancelled" if (bridge_state == "cancelled" and verdict != "failed") else "failed"
                return _make_failure_result(final_state)
            res: dict[str, Any] = {
                "state": "timeout",
                "green": False,
                "exit_code": 3,
                "repo_slug": slug,
                "commit_sha": clean_sha,
                "bridge_seq": bridge_seq,
                "bridge_state": bridge_state,
                "runs": runs,
                "checks": checks_map,
                "failed_checks": failed_checks,
                "pending_checks": pending_checks,
                "failure_summaries": [],
                "summary_text": f"TIMEOUT after {int(timeout_s)}s (bridge_state={bridge_state}, pending={', '.join(pending_checks) or 'none'})",
                "elapsed_seconds": round(max(0.0, now - start_ts), 3),
            }
            if last_forgejo_error:
                res["forgejo_error"] = last_forgejo_error
            if last_bridge_error:
                res["bridge_error"] = last_bridge_error
            return res

        remaining = max(1.0, deadline - now)
        wait_s = min(float(max_chunk), remaining)
        if green_since is not None and settle_s > 0.0:
            rem_settle = max(1.0, settle_s - (now - green_since))
            wait_s = min(wait_s, rem_settle)
        elif verdict == "empty" and now < appear_deadline:
            rem_appear = max(1.0, appear_deadline - now)
            wait_s = min(wait_s, rem_appear)
        chunk_wait = max(1, min(MAX_BRIDGE_WAIT_SECONDS, int(wait_s)))

        prev_seq = bridge_seq
        timed_out_chunk = True
        try:
            wait_snap = bridge.wait_chunk(
                slug,
                clean_sha,
                since=prev_seq,
                wait_seconds=chunk_wait,
            )
            _apply_bridge_snap(wait_snap)
            timed_out_chunk = bool(wait_snap.get("timed_out", bridge_seq <= prev_seq))
            last_bridge_error = ""
        except CIBridgeAuthError as exc:
            return {
                "state": "auth_error",
                "green": False,
                "exit_code": 2,
                "repo_slug": slug,
                "commit_sha": clean_sha,
                "bridge_seq": bridge_seq,
                "bridge_state": bridge_state,
                "runs": runs,
                "checks": checks_map,
                "failed_checks": failed_checks,
                "pending_checks": pending_checks,
                "failure_summaries": [],
                "summary_text": "",
                "error": redact_secrets(str(exc)),
                "elapsed_seconds": round(max(0.0, clock() - start_ts), 3),
            }
        except CIBridgeError as exc:
            last_bridge_error = redact_secrets(str(exc))
            sleep_for = min(float(chunk_wait), max(0.0, deadline - clock()))
            if sleep_for > 0:
                sleep_fn(sleep_for)

        after_now = clock()
        should_poll_forgejo = (
            not timed_out_chunk
            or bridge_seq > prev_seq
            or green_since is not None
            or (after_now - last_forgejo_poll) >= poll_interval
            or after_now >= deadline
        )
        if should_poll_forgejo:
            verdict, _, _, _, _ = _poll_forgejo()
            last_forgejo_poll = clock()


def format_ci_wait_result(result: Mapping[str, Any]) -> str:
    """Render concise human/agent-readable status for `factory-ctl ci-wait`."""
    state = str(result.get("state") or "unknown").upper()
    repo_slug = str(result.get("repo_slug") or "?")
    sha = str(result.get("commit_sha") or "?")[:12]
    elapsed = result.get("elapsed_seconds")
    elapsed_str = f" | {elapsed:.1f}s" if isinstance(elapsed, (int, float)) else ""
    lines = [f"{state}: {repo_slug} @ {sha}{elapsed_str}"]

    if state == "GREEN":
        checks = result.get("checks") if isinstance(result.get("checks"), Mapping) else {}
        if checks:
            lines.append(f"Checks ({len(checks)}): " + ", ".join(f"{k}={v}" for k, v in sorted(checks.items())))
        return "\n".join(lines) + "\n"

    if state == "AUTH_ERROR":
        lines.append(f"Error: {redact_secrets(str(result.get('error') or 'authentication failed'))}")
        return "\n".join(lines) + "\n"

    failed_checks = list(result.get("failed_checks") or [])
    if failed_checks:
        lines.append("Failed checks: " + ", ".join(str(c) for c in failed_checks))
    pending_checks = list(result.get("pending_checks") or [])
    if pending_checks:
        lines.append("Pending checks: " + ", ".join(str(c) for c in pending_checks))
    summary = str(result.get("summary_text") or "").strip()
    if summary:
        lines.append("")
        lines.append(redact_secrets(summary))
    if result.get("forgejo_error"):
        lines.append(f"Forgejo error: {redact_secrets(str(result['forgejo_error']))}")
    if result.get("bridge_error"):
        lines.append(f"Bridge error: {redact_secrets(str(result['bridge_error']))}")
    return "\n".join(lines) + "\n"
