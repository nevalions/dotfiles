"""Structured persistent operator alerts for blocked standalone repo bootstraps."""

from __future__ import annotations

import re
import shlex
from typing import Any, Mapping, Sequence

REPO_INIT_ALERT_SOURCE = "repo_init_blocked"
DEFAULT_FORGEJO_WEB_BASE = "https://git.butakov.su"
DEFAULT_FORGEJO_OWNER = "nevalions"

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*:\s*(?:token|bearer)\s+)\S+")
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@]+@")
_KEY_VALUE_SECRET_RE = re.compile(
    r"(?i)(?<!-)\b(access_token|api_key|honcho_api_key|forgejo_token|gitea_token|private_token)(\s*[=:]\s*)\S+"
)
_REQUIRED_SCOPES_RE = re.compile(r"required scope\(s\)\s*:\s*\[([^\]]+)\]", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(r"\bhttp\s+(\d{3})\b", re.IGNORECASE)
_KNOWN_SCOPES: tuple[str, ...] = (
    "write:user",
    "write:organization",
    "read:repository",
    "read:user",
)
_SCOPE_ERROR_RE = re.compile(
    r"\bhttp\s+403\b|\b403\b|pre-flight scope check|lacks required scope|required scope\(s\)|"
    r"missing\s+(?:write:user|write:organization|read:repository|read:user)|"
    r"(?:write:user|write:organization|read:repository|read:user)\s+scope",
    re.IGNORECASE,
)
_MISSING_REMOTE_REPO_INIT_RE = re.compile(
    r"forgejo token file not found|forgejo token file is empty|"
    r"repository not found|does not appear to be a git repository|"
    r"could not read from remote repository|repository\b[^\n]*does not exist|missing remote",
    re.IGNORECASE,
)
_MISSING_REMOTE_PUSH_RE = re.compile(
    r"repository not found|does not appear to be a git repository|"
    r"could not read from remote repository|repository\b[^\n]*does not exist|missing remote|"
    r"\b404\b|\b403\b|permission denied|access denied|not found",
    re.IGNORECASE,
)


def repo_init_dedupe_key(owner: str, name: str) -> str:
    return f"repo-init:{owner.strip()}/{name.strip()}"


def _is_valid_slug(segment: str) -> bool:
    return bool(segment) and segment not in (".", "..") and bool(_SLUG_RE.match(segment))


def parse_repo_owner_and_name(
    repo_name: str,
    *,
    default_owner: str = DEFAULT_FORGEJO_OWNER,
) -> tuple[str, str] | None:
    raw = str(repo_name or "").strip()
    if not raw or "\\" in raw or raw.startswith("/") or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    parts = raw.split("/")
    if len(parts) == 1:
        owner = str(default_owner or DEFAULT_FORGEJO_OWNER).strip()
        name = parts[0].strip()
    elif len(parts) == 2:
        owner = parts[0].strip()
        name = parts[1].strip()
    else:
        return None
    if not (_is_valid_slug(owner) and _is_valid_slug(name)):
        return None
    return (owner, name)


def scrub_repo_init_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    scrubbed = str(text or "")
    for raw_secret in extra_secrets:
        if not raw_secret:
            continue
        secret = str(raw_secret)
        if secret:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
        stripped = secret.strip()
        if stripped and stripped != secret:
            scrubbed = scrubbed.replace(stripped, "[REDACTED]")
    scrubbed = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", scrubbed)
    scrubbed = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", scrubbed)
    scrubbed = _KEY_VALUE_SECRET_RE.sub(r"\1\2[REDACTED]", scrubbed)
    return scrubbed


def _extract_scopes(error: str, payload: Mapping[str, Any]) -> list[str]:
    scopes: list[str] = []
    raw_payload_scopes = payload.get("required_scopes")
    if isinstance(raw_payload_scopes, (list, tuple)):
        for item in raw_payload_scopes:
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in scopes:
                scopes.append(cleaned)
    match = _REQUIRED_SCOPES_RE.search(error)
    if match:
        for item in match.group(1).split(","):
            cleaned = item.strip().strip("'\"")
            if cleaned and cleaned not in scopes:
                scopes.append(cleaned)
    low = error.lower()
    for known in _KNOWN_SCOPES:
        if known in low and known not in scopes:
            scopes.append(known)
    return scopes


def _extract_http_status(error: str, payload: Mapping[str, Any]) -> int | None:
    raw_status = payload.get("http_status")
    if isinstance(raw_status, int) and not isinstance(raw_status, bool):
        return raw_status
    match = _HTTP_STATUS_RE.search(error)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    if re.search(r"\b403\b", error):
        return 403
    if re.search(r"\b404\b", error):
        return 404
    return None


def classify_repo_init_blocker(
    *,
    stage: str,
    error: str,
    repo_init_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    norm_stage = str(stage or "").strip()
    err = str(error or "")
    payload = repo_init_payload if isinstance(repo_init_payload, Mapping) else {}
    error_code = str(payload.get("error_code") or "").strip().lower()

    if norm_stage == "repo_init":
        if error_code == "forgejo_scope_error" or _SCOPE_ERROR_RE.search(err):
            return {
                "reason_code": "forgejo_scope_403",
                "http_status": _extract_http_status(err, payload),
                "required_scopes": _extract_scopes(err, payload),
            }
        if error_code in ("forgejo_token_missing", "missing_remote_repo") or _MISSING_REMOTE_REPO_INIT_RE.search(err):
            return {
                "reason_code": "missing_remote_repo",
                "http_status": _extract_http_status(err, payload),
                "required_scopes": [],
            }
        return None

    if norm_stage in ("git_push", "bd_dolt_push"):
        if error_code in ("forgejo_token_missing", "missing_remote_repo") or _MISSING_REMOTE_PUSH_RE.search(err):
            return {
                "reason_code": "missing_remote_repo",
                "http_status": _extract_http_status(err, payload),
                "required_scopes": [],
            }
        return None

    if norm_stage == "honcho_provision":
        return {
            "reason_code": "honcho_provision_failed",
            "http_status": _extract_http_status(err, payload),
            "required_scopes": [],
        }

    if norm_stage == "git_commit":
        return {
            "reason_code": "git_commit_failed",
            "http_status": None,
            "required_scopes": [],
        }

    if norm_stage == "onboard":
        return {
            "reason_code": "onboard_beads_failed",
            "http_status": None,
            "required_scopes": [],
        }

    if norm_stage == "fleet_sync":
        return {
            "reason_code": "fleet_sync_failed",
            "http_status": None,
            "required_scopes": [],
        }

    if norm_stage == "proactive_register":
        return {
            "reason_code": "proactive_register_failed",
            "http_status": None,
            "required_scopes": [],
        }

    return None


def build_repo_init_blocked_alert(
    *,
    owner: str,
    name: str,
    reason_code: str,
    error: str = "",
    issue_id: str = "",
    repo_dir: str = "",
    default_branch: str = "main",
    private: bool = True,
    required_scopes: Sequence[str] = (),
    http_status: int | None = None,
    web_base: str = DEFAULT_FORGEJO_WEB_BASE,
    action_id: str = "",
    thought_id: str = "",
    handoff_title: str = "",
    subdomain: str = "",
    onboard_failed_targets: Sequence[str] = (),
    onboard_enabled: bool | None = None,
    fleet_sync_enabled: bool | None = None,
    proactive_register_enabled: bool | None = None,
    extra_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    clean_owner = str(owner or "").strip()
    clean_name = str(name or "").strip()
    clean_issue = str(issue_id or "").strip()
    clean_reason = str(reason_code or "missing_remote_repo").strip()
    clean_subdomain = str(subdomain or "").strip()
    failed_targets = [str(t).strip() for t in onboard_failed_targets if str(t).strip()]
    repo_slug = f"{clean_owner}/{clean_name}"
    dedupe_key = repo_init_dedupe_key(clean_owner, clean_name)
    base = (web_base or DEFAULT_FORGEJO_WEB_BASE).rstrip("/")
    repo_url = f"{base}/{clean_owner}/{clean_name}"
    create_url = f"{base}/repo/create"
    scopes = [str(s).strip() for s in required_scopes if str(s).strip()]

    retry_parts = ["factory-ctl", "repo-init", clean_name, "--owner", clean_owner]
    if repo_dir:
        retry_parts.extend(["--repo-dir", str(repo_dir)])
    if not private:
        retry_parts.append("--no-private")
    if default_branch and default_branch != "main":
        retry_parts.extend(["--default-branch", str(default_branch)])
    if clean_subdomain:
        retry_parts.extend(["--subdomain", clean_subdomain])
    if onboard_enabled is False:
        retry_parts.append("--no-onboard")
    if fleet_sync_enabled is False:
        retry_parts.append("--no-fleet-sync")
    if proactive_register_enabled is False:
        retry_parts.append("--no-proactive-register")
    if clean_issue:
        retry_parts.extend(["--issue", clean_issue])
    retry_parts.append("--json")
    retry_cmd = " ".join(shlex.quote(part) for part in retry_parts)

    target_dir = str(repo_dir) if repo_dir else f"~/code/{clean_name}"
    if clean_reason == "forgejo_scope_403":
        scope_label = ", ".join(scopes) if scopes else "write:user / write:organization"
        one_time_action = (
            f"Create empty Forgejo repo {repo_slug} at {create_url} (no auto-init), "
            f"or provision ~/.config/forgejo/token-repo-admin (chmod 600) with required scope(s) [{scope_label}]"
        )
        raw_title = f"Repo bootstrap blocked (Forgejo 403): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after Forgejo repo/token is ready: {retry_cmd}"
    elif clean_reason == "repo_missing_beads":
        one_time_action = (
            f"Create empty Forgejo repo {repo_slug} at {create_url} if missing and "
            f"initialize Beads in {target_dir} via {retry_cmd}"
        )
        raw_title = f"Repo bootstrap blocked (missing .beads): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after Forgejo repo/token is ready: {retry_cmd}"
    elif clean_reason == "repo_not_cloned":
        one_time_action = (
            f"Create empty Forgejo repo {repo_slug} at {create_url} (no auto-init) "
            f"and ensure ~/.config/forgejo/token-repo-admin exists before retrying repo-init"
        )
        raw_title = f"Repo bootstrap blocked (not cloned): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after Forgejo repo/token is ready: {retry_cmd}"
    elif clean_reason == "honcho_provision_failed":
        one_time_action = (
            f"Check Honcho API connectivity and HONCHO_API_KEY configuration, "
            f"then retry repo-init for {repo_slug} (idempotent)"
        )
        raw_title = f"Repo bootstrap blocked (Honcho provision failed): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after Honcho access is fixed (idempotent): {retry_cmd}"
    elif clean_reason == "git_commit_failed":
        one_time_action = (
            f"Inspect git status, hooks, and author identity in {target_dir} and resolve the commit error "
            f"before retrying repo-init for {repo_slug} (idempotent)"
        )
        raw_title = f"Repo bootstrap blocked (git commit failed): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after fixing git commit state (idempotent): {retry_cmd}"
    elif clean_reason == "onboard_beads_failed":
        targets_label = ", ".join(failed_targets) if failed_targets else "target repo(s)"
        one_time_action = (
            f"Fix Beads access/sync for failed onboarding target(s) [{targets_label}], "
            f"then retry repo-init for {repo_slug} (idempotent — existing open beads are skipped)"
        )
        raw_title = f"Repo onboarding blocked ({targets_label}): {repo_slug}"
        retry_option = (
            f"1) (Recommended) Retry repo-init to create only missing onboarding beads (idempotent): {retry_cmd}"
        )
    elif clean_reason == "fleet_sync_failed":
        one_time_action = (
            f"Inspect connectivity and dotfiles/beads bootstrap state on the failed online hc fleet worker(s), "
            f"then retry fleet clone-repo or repo-init for {repo_slug} (idempotent)"
        )
        raw_title = f"Repo fleet clone/bootstrap failed: {repo_slug}"
        retry_option = (
            f"1) (Recommended) Retry repo-init to clone/bootstrap missing workers (idempotent): {retry_cmd}"
        )
    elif clean_reason == "proactive_register_failed":
        one_time_action = (
            f"Inspect ~/.config/factory/proactive.json readability/JSON validity and permissions, "
            f"then retry repo-init for {repo_slug} (idempotent)"
        )
        raw_title = f"Repo proactive registration failed: {repo_slug}"
        retry_option = (
            f"1) (Recommended) Retry repo-init after fixing proactive.json (idempotent): {retry_cmd}"
        )
    else:
        one_time_action = (
            f"Create empty Forgejo repo {repo_slug} at {create_url} (no auto-init) "
            f"and ensure ~/.config/forgejo/token-repo-admin exists with repository access"
        )
        raw_title = f"Repo bootstrap blocked (missing remote): {repo_slug}"
        retry_option = f"1) (Recommended) Retry repo-init after Forgejo repo/token is ready: {retry_cmd}"

    context_parts: list[str] = []
    if http_status is not None:
        context_parts.append(f"HTTP {http_status}")
    if failed_targets:
        context_parts.append(f"failed_targets={','.join(failed_targets)}")
    if handoff_title:
        context_parts.append(f"handoff={scrub_repo_init_secrets(handoff_title, extra_secrets)[:120]}")
    if action_id:
        context_parts.append(f"action_id={action_id}")
    if thought_id:
        context_parts.append(f"thought_id={thought_id}")
    if error:
        context_parts.append(scrub_repo_init_secrets(error, extra_secrets)[:400])
    context = "; ".join(context_parts) if context_parts else clean_reason

    lines: list[str] = []
    if clean_issue:
        lines.append(f"Bead: {clean_issue} ({clean_name})")
    lines.extend(
        [
            f"Repo: {repo_slug} ({repo_url})",
            f"Decision: Unblock standalone repo bootstrap for {repo_slug}",
            f"Context: {context}",
            f"Action: {one_time_action}",
            "Options:",
            retry_option,
            "2) Redirect handoff to an existing onboarded repository instead",
            f"3) Dismiss / cancel standalone repo bootstrap for {repo_slug}",
            "Recommended: Option 1",
        ]
    )

    title = scrub_repo_init_secrets(raw_title, extra_secrets)
    body = scrub_repo_init_secrets("\n".join(lines), extra_secrets)
    return {
        "title": title,
        "body": body,
        "source": REPO_INIT_ALERT_SOURCE,
        "dedupe_key": dedupe_key,
        "sound": "request",
        "repo": clean_name,
        "repo_slug": repo_slug,
        "repo_url": repo_url,
        "create_url": create_url,
        "retry_cmd": retry_cmd,
        "one_time_action": scrub_repo_init_secrets(one_time_action, extra_secrets),
        "reason_code": clean_reason,
        "required_scopes": scopes,
        "issue_id": clean_issue,
    }
