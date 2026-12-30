"""Thinker M2M multi-stage organizer, Jev Gate 1/2 router, AGY analyzer, and Bead executor."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse

from .artifacts import FACTORY_DIR_NAME, _cleanup_audit_env, prepare_isolated_agy_home, read_json
from .beads import (
    _extract_json,
    _extract_single_issue_dict,
    _run_bd_readonly,
    close_bead,
    collect_local_beads,
    discover_local_bead_repos,
    file_bead,
    has_onboarded_beads,
    iter_code_repo_candidates,
    list_open_beads,
)
from .git_freshness import ephemeral_origin_worktree
from .jev_questions import (
    DEFAULT_CONFIG_DIR,
    FactoryJevRouter,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    THINKER_ENTRY_KINDS,
    THINKER_STAGE2_VERDICTS,
    agy_model_args,
    read_secure_env_key,
)
from .ledger import FactoryLedger
from .llm_router import FlashRouter, load_flash_providers_from_config, request_json_with_socks_fallback
from .repo_init_alerts import (
    REPO_INIT_ALERT_SOURCE,
    build_repo_init_blocked_alert,
    parse_repo_owner_and_name,
    repo_init_dedupe_key,
)
from .telemetry import parse_agy_stream_json
from .wiki_hub import resolve_wiki_dir

DEFAULT_THINKER_BASE_URL = "https://thinker.butakov.su"
DEFAULT_THINKER_WATCH_CONFIG_PATH = DEFAULT_CONFIG_DIR / "thinker-watch.json"

ENV_CONFIG_PATH = "FACTORY_THINKER_WATCH_CONFIG"
ENV_PAUSED = "FACTORY_THINKER_WATCH_PAUSED"
ENV_URL = "FACTORY_THINKER_URL"
ENV_TOKEN = "THINKER_FACTORY_TOKEN"

VALID_STAGE2_MODEL_TIERS: tuple[str, ...] = (
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    MODEL_BRAIN,
)
VALID_ISSUE_TYPES: tuple[str, ...] = ("task", "feature", "bug", "chore")
VALID_CANDIDATE_SOURCE_KINDS: tuple[str, ...] = ("global_decision", "thought", "wiki", "bead")
WIKI_RW_SUBDIRS: tuple[str, ...] = ("topics", "sources", "synthesis", "entities")
VALID_BEAD_IMPL_STATUSES: tuple[str, ...] = (
    "queued",
    "bead_created",
    "planned",
    "implementing",
    "review",
    "pr_ci",
    "deploying",
    "done",
    "blocked",
    "failed",
    "cancelled",
)
TERMINAL_BEAD_IMPL_STATUSES: frozenset[str] = frozenset({"done", "failed", "cancelled"})
VALID_FORGEJO_PR_STATES: tuple[str, ...] = ("open", "merged", "closed")
VALID_FORGEJO_CI_STATUSES: tuple[str, ...] = ("success", "pending", "failure", "error")
DEFAULT_PROGRESS_HEARTBEAT_S: float = 900.0
DEFAULT_CATALOG_SYNC_INTERVAL_S: float = 900.0
_CANCELLED_CLOSE_REASON_TOKENS: tuple[str, ...] = (
    "duplicate",
    "superseded",
    "cancel",
    "wontfix",
    "won't fix",
    "obsolete",
)
_BLOCKED_LANE_STATUSES: frozenset[str] = frozenset({"AWAIT_INTAKE", "NEEDS_USER", "NEEDS_CEO", "BLOCKED_LANE", "HELD"})
_TERMINAL_LANE_STATUSES: frozenset[str] = frozenset({"DONE", "CLEANED", "CANCELLED"})
_UNSET: Any = object()
_SAFE_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_TOKEN_RE = re.compile(r"[\w\u0400-\u04FF]+", re.UNICODE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _parse_bool_env(val: str | None) -> bool | None:
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in _TRUTHY:
        return True
    if s in _FALSY:
        return False
    return None


def _clamp_int(val: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _clamp_float(val: Any, default: float, low: float, high: float | None = None) -> float:
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    out = max(low, parsed)
    if high is not None:
        out = min(high, out)
    return out


def _normalize_base_url(raw: str | None) -> str:
    url = str(raw or "").strip().rstrip("/")
    return url or DEFAULT_THINKER_BASE_URL


def _resolve_worker_id(worker_id: str | None) -> str:
    cleaned = str(worker_id or "").strip()
    if not cleaned:
        try:
            host = socket.gethostname().strip()
        except OSError:
            host = "localhost"
        cleaned = f"factory-{host or 'localhost'}"
    return cleaned[:128]


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    candidates: list[str] = [raw]
    m = _CODE_FENCE_RE.search(raw)
    if m:
        candidates.insert(0, m.group(1).strip())
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start : end + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _tokenize(text: str) -> set[str]:
    return {tok.lower() for tok in _TOKEN_RE.findall(text or "") if len(tok) >= 3}


def _format_utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc_iso_ts(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return None
    if s[-1] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _sanitize_http_url(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or len(s) > 2048:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in s):
        return None
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return s


def _is_safe_repo_segment(seg: str) -> bool:
    return bool(seg and seg not in (".", "..") and _SAFE_REPO_SEGMENT_RE.match(seg))


def _validate_repo_name(repo_name: str) -> tuple[str | None, str | None, str | None]:
    raw = str(repo_name or "").strip()
    if not raw:
        return (None, None, "missing_repo_name")
    if "\\" in raw or raw.startswith("/") or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return (None, None, "invalid_repo_name")
    parts = raw.split("/")
    if len(parts) == 1:
        if not _is_safe_repo_segment(parts[0]):
            return (None, None, "invalid_repo_name")
        return (parts[0], parts[0], None)
    if len(parts) == 2:
        if not (_is_safe_repo_segment(parts[0]) and _is_safe_repo_segment(parts[1])):
            return (None, None, "invalid_repo_name")
        return (parts[1], f"{parts[0]}/{parts[1]}", None)
    return (None, None, "invalid_repo_name")


def _resolve_repo_for_analyze(repo_name: str, repos: Sequence[Path]) -> Path | None:
    short_name, normalized_name, err_code = _validate_repo_name(repo_name)
    if err_code is not None or not short_name:
        return None
    repo_map = {p.name: p for p in repos}
    return repo_map.get(normalized_name or "") or repo_map.get(short_name)


def _diagnose_local_checkout(path: Path, display_name: str, host: str) -> tuple[str, str]:
    beads_dir = path / ".beads"
    if (beads_dir / "redirect").is_file():
        return (
            "repo_beads_redirect",
            f"Repository '{display_name}' at {path} on {host} uses a .beads/redirect file instead of a primary Beads store. Run against the primary clone or switch the task to manual mode.",
        )
    if (path / ".git").is_file():
        return (
            "repo_git_worktree",
            f"Repository '{display_name}' at {path} on {host} is a git worktree (.git file), not a primary clone. Use the primary clone with Beads initialized or switch the task to manual mode.",
        )
    if not beads_dir.is_dir():
        return (
            "repo_missing_beads",
            f"Repository '{display_name}' is cloned at {path} on {host} but is missing .beads/. Run 'bd init' (or repo-init) in {path}, or switch the task to manual mode.",
        )
    return (
        "repo_missing_beads",
        f"Repository '{display_name}' at {path} on {host} does not have a usable .beads/ store. Verify .beads/ (bd init / repo-init) or switch the task to manual mode.",
    )


def _resolve_bead_action_repo(
    repo_name: str,
    repos: Sequence[Path],
    *,
    home_dir: Path | None = None,
    enforce_beads_on_discovered: bool = True,
) -> tuple[Path | None, str | None, str | None]:
    try:
        host = socket.gethostname().strip() or "localhost"
    except OSError:
        host = "localhost"
    short_name, normalized_name, err_code = _validate_repo_name(repo_name)
    if err_code == "missing_repo_name":
        return (
            None,
            "missing_repo_name",
            f"Thinker bead action is missing a target repository name on {host}; set a valid repo or switch the task to manual mode.",
        )
    if err_code == "invalid_repo_name" or not short_name or not normalized_name:
        return (
            None,
            "invalid_repo_name",
            f"Invalid repository name {repo_name!r} on {host} (expected 'repo' or 'owner/repo' without path traversal); fix the repo name or switch the task to manual mode.",
        )

    repo_map: dict[str, Path] = {}
    for p in repos:
        repo_map.setdefault(p.name, p)
    repo_path = repo_map.get(short_name)
    if repo_path is not None:
        if enforce_beads_on_discovered and not has_onboarded_beads(repo_path):
            code, msg = _diagnose_local_checkout(repo_path, normalized_name, host)
            return (None, code, msg)
        return (repo_path, None, None)

    base_home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    candidates: list[Path] = []
    if short_name in ("dotfiles", "ansible"):
        candidates.append(base_home / short_name)
    code_dir = base_home / "code"
    direct_code = code_dir / short_name
    candidates.append(direct_code)
    for cand in iter_code_repo_candidates(code_dir):
        if cand != direct_code and cand.name == short_name:
            candidates.append(cand)
    for candidate in candidates:
        try:
            if candidate.is_dir():
                code, msg = _diagnose_local_checkout(candidate, normalized_name, host)
                return (None, code, msg)
        except OSError:
            continue
    return (
        None,
        "repo_not_cloned",
        f"Repository '{normalized_name}' is not cloned locally on {host} (expected under {base_home / 'code' / short_name}). Clone it and initialize Beads (bd init / repo-init), or switch the task to manual mode.",
    )


def _read_worktree_artifacts(
    worktree_path: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    if not worktree_path:
        return (None, None, None)
    try:
        fdir = Path(worktree_path) / FACTORY_DIR_NAME
        if not fdir.is_dir():
            return (None, None, None)
        delivery = read_json(fdir / "delivery.json")
        blocker = read_json(fdir / "blocker.json")
        intake = read_json(fdir / "intake_questions.json")
    except OSError:
        return (None, None, None)
    return (
        delivery if isinstance(delivery, dict) else None,
        blocker if isinstance(blocker, dict) else None,
        intake if isinstance(intake, dict) else None,
    )


def _extract_delivery_meta(
    delivery: Mapping[str, Any] | None,
    *,
    lane: Any = None,
    release: Any = None,
) -> tuple[str | None, str | None]:
    pr_candidates: list[Any] = []
    if release is not None:
        pr_candidates.append(getattr(release, "pr_url", None))
    if isinstance(delivery, Mapping):
        pr_candidates.append(delivery.get("pr_url"))
    if release is not None:
        pr_candidates.append(getattr(release, "kube_pr_url", None))
    pr_url: str | None = None
    for cand in pr_candidates:
        cleaned = _sanitize_http_url(cand)
        if cleaned is not None:
            pr_url = cleaned
            break

    sha_candidates: list[Any] = []
    if release is not None:
        sha_candidates.append(getattr(release, "commit_sha", None))
    if isinstance(delivery, Mapping):
        sha_candidates.extend(
            [
                delivery.get("merge_commit_sha"),
                delivery.get("commit_sha"),
                delivery.get("remote_sha"),
                delivery.get("source_sha"),
            ]
        )
    commit_sha: str | None = None
    for cand in sha_candidates:
        s = str(cand or "").strip()
        if s:
            commit_sha = s[:128]
            break
    return (pr_url, commit_sha)


def _extract_blocker_reason(
    lane: Any = None,
    *,
    blocker: Mapping[str, Any] | None = None,
    intake_questions: Mapping[str, Any] | None = None,
    delivery: Mapping[str, Any] | None = None,
    release: Any = None,
    for_release: bool = False,
) -> str | None:
    if for_release and release is not None:
        r_status = str(getattr(release, "status", "") or "").strip()
        if r_status == "await_deploy_approval":
            cur_stage = getattr(release, "current_stage", None)
            stage_name = ""
            if isinstance(cur_stage, Mapping):
                stage_name = str(
                    cur_stage.get("name") or cur_stage.get("env") or cur_stage.get("target") or ""
                ).strip()
            if not stage_name:
                stage_name = "deploy"
            risk_flags = [
                str(f).strip() for f in (getattr(release, "risk_flags", None) or ()) if str(f).strip()
            ]
            msg = f"Awaiting deploy approval for stage '{stage_name}'"
            if risk_flags:
                msg += f" (risk flags: {', '.join(risk_flags)})"
            return msg[:2000]
        err_sum = str(getattr(release, "error_summary", "") or "").strip()
        if err_sum:
            return err_sum[:2000]
        failed_checks = [
            str(c).strip() for c in (getattr(release, "failed_checks", None) or ()) if str(c).strip()
        ]
        if failed_checks:
            return f"Failed checks: {', '.join(failed_checks)}"[:2000]
        rollout_detail = str(getattr(release, "rollout_detail", "") or "").strip()
        if rollout_detail:
            return rollout_detail[:2000]
        return f"Release {r_status or 'failed'}"[:2000]

    if lane is not None:
        summary = str(getattr(lane, "blocker_summary", "") or "").strip()
        if summary:
            return summary[:2000]
    if isinstance(blocker, Mapping):
        for key in ("summary", "reason", "failure", "error", "decision", "detail", "context"):
            val = str(blocker.get(key) or "").strip()
            if val:
                return val[:2000]
    if isinstance(delivery, Mapping):
        d_status = str(delivery.get("status") or "").strip().lower()
        if d_status in ("ci_failed", "ci_timeout", "failed", "blocked", "error", "needs_user"):
            for key in ("summary", "reason", "error", "detail", "blocker"):
                val = str(delivery.get(key) or "").strip()
                if val:
                    return val[:2000]
    if isinstance(intake_questions, Mapping):
        raw_qs = intake_questions.get("questions")
        if isinstance(raw_qs, Sequence) and not isinstance(raw_qs, (str, bytes)):
            qs = [str(q).strip() for q in raw_qs if str(q).strip()]
            if qs:
                return f"Awaiting intake answers: {'; '.join(qs[:5])}"[:2000]
    if lane is not None:
        l_status = str(getattr(lane, "status", "") or "").strip()
        l_stage = str(getattr(lane, "stage", "") or "").strip()
        if l_stage:
            return f"Lane is {l_status} at stage {l_stage}"[:2000]
        if l_status:
            return f"Lane is {l_status}"[:2000]
    return None


def _map_factory_state_to_progress(
    lane: Any = None,
    release: Any = None,
    *,
    delivery: Mapping[str, Any] | None = None,
    blocker: Mapping[str, Any] | None = None,
    intake_questions: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    use_release = False
    if release is not None:
        if lane is None:
            use_release = True
        else:
            l_status = str(getattr(lane, "status", "") or "").strip()
            l_stage = str(getattr(lane, "stage", "") or "").strip()
            if l_status in ("DONE", "CLEANED", "CANCELLED"):
                use_release = True
            elif l_stage in ("deliver", "closeout", "done"):
                use_release = True
            elif float(getattr(release, "updated_at", 0.0) or 0.0) >= float(getattr(lane, "updated_at", 0.0) or 0.0):
                use_release = True

    lane_id = str(getattr(lane, "lane_id", "") or getattr(release, "lane_id", "") or "").strip() or None
    pr_url, commit_sha = _extract_delivery_meta(delivery, lane=lane, release=release)

    if use_release and release is not None:
        r_status = str(getattr(release, "status", "") or "").strip()
        if r_status == "post_merge_ci":
            impl_status = "pr_ci"
        elif r_status == "await_deploy_approval":
            impl_status = "blocked"
        elif r_status in ("watching_autodeploy", "deploying", "verifying_rollout"):
            impl_status = "deploying"
        elif r_status in ("deployed", "ci_green"):
            impl_status = "done"
        elif r_status == "skipped":
            if lane is not None and str(getattr(lane, "status", "") or "").strip() in ("DONE", "CLEANED"):
                impl_status = "done"
            else:
                impl_status = "cancelled"
        elif r_status in ("ci_failed", "deploy_failed", "rollout_failed"):
            impl_status = "failed"
        else:
            return None
        blocker_reason = (
            _extract_blocker_reason(release=release, for_release=True)
            if impl_status in ("blocked", "failed")
            else None
        )
        repo_name = str(getattr(release, "repo_name", "") or "").strip()
        machine = str(getattr(release, "machine", "") or "").strip()
        notes = f"release:{r_status}"
        if repo_name:
            notes += f" repo:{repo_name}"
        if machine:
            notes += f" machine:{machine}"
        return {
            "impl_status": impl_status,
            "lane_id": lane_id,
            "pr_url": pr_url,
            "commit_sha": commit_sha,
            "blocker_reason": blocker_reason,
            "notes": notes,
            "source": "release",
            "machine": machine,
            "updated_at": float(getattr(release, "updated_at", 0.0) or 0.0),
        }

    if lane is None:
        return None
    l_status = str(getattr(lane, "status", "") or "").strip()
    l_stage = str(getattr(lane, "stage", "") or "").strip()
    delivery_status = str((delivery or {}).get("status") or "").strip().lower()
    if l_status == "CANCELLED":
        impl_status = "cancelled"
    elif l_status in _BLOCKED_LANE_STATUSES:
        impl_status = "failed" if delivery_status in ("ci_failed", "ci_timeout", "failed") else "blocked"
    elif l_status in ("DONE", "CLEANED"):
        impl_status = "pr_ci" if delivery_status == "pr_open" else "done"
    else:
        stage_map = {
            "plan": "planned",
            "implement": "implementing",
            "review": "review",
            "deliver": "pr_ci",
            "closeout": "pr_ci",
            "done": "done",
        }
        impl_status = stage_map.get(l_stage, "")
        if not impl_status:
            return None
    blocker_reason = (
        _extract_blocker_reason(
            lane,
            blocker=blocker,
            intake_questions=intake_questions,
            delivery=delivery,
            for_release=False,
        )
        if impl_status in ("blocked", "failed")
        else None
    )
    repo_name = str(getattr(lane, "repo_name", "") or "").strip()
    machine = str(getattr(lane, "machine", "") or "").strip()
    notes = f"lane:{l_status}/{l_stage}"
    if repo_name:
        notes += f" repo:{repo_name}"
    if machine:
        notes += f" machine:{machine}"
    return {
        "impl_status": impl_status,
        "lane_id": lane_id,
        "pr_url": pr_url,
        "commit_sha": commit_sha,
        "blocker_reason": blocker_reason,
        "notes": notes,
        "source": "lane",
        "machine": machine,
        "updated_at": float(getattr(lane, "updated_at", 0.0) or 0.0),
    }


def _is_manual_override_response(resp: Mapping[str, Any] | None) -> bool:
    if not isinstance(resp, Mapping):
        return False
    if str(resp.get("ignored_reason") or "").strip() == "manual_override_active":
        return True
    action = resp.get("action")
    if isinstance(action, Mapping):
        if bool(action.get("manual_override")):
            return True
        if str(action.get("execution_mode") or "").strip() == "manual":
            return True
    if bool(resp.get("manual_override")):
        return True
    if str(resp.get("execution_mode") or "").strip() == "manual":
        return True
    return False


def _is_endpoint_unsupported(exc: ThinkerApiError) -> bool:
    if exc.status_code in (405, 501):
        return True
    if exc.status_code == 404:
        return "bead action not found" not in str(exc.body or "").lower()
    return False


def _is_progress_endpoint_unsupported(exc: ThinkerApiError) -> bool:
    return _is_endpoint_unsupported(exc)


def _lookup_local_bead_state(
    repo_path: Path,
    issue_id: str,
    *,
    timeout: float = 8.0,
) -> tuple[str | None, str]:
    """Return `(normalized_status, close_reason)` for a local bead via `bd --readonly show`."""
    clean_id = str(issue_id or "").strip()
    if not clean_id or not repo_path.is_dir() or not has_onboarded_beads(repo_path):
        return (None, "")
    try:
        proc = _run_bd_readonly(
            repo_path,
            ["show", clean_id, "--json"],
            timeout=timeout,
            max_lock_retries=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (None, "")
    if proc.returncode != 0:
        return (None, "")
    parsed = _extract_json(proc.stdout)
    raw = _extract_single_issue_dict(parsed) if parsed is not None else None
    if not isinstance(raw, Mapping):
        return (None, "")
    status = str(raw.get("status") or "").strip().lower() or None
    close_reason = str(raw.get("close_reason") or "").strip()
    return (status, close_reason)


def _classify_closed_bead_status(close_reason: str) -> str:
    low = str(close_reason or "").strip().lower()
    if any(tok in low for tok in _CANCELLED_CLOSE_REASON_TOKENS):
        return "cancelled"
    return "done"


def _extract_action_last_synced_at(resp: Mapping[str, Any] | None) -> str | None:
    if not isinstance(resp, Mapping):
        return None
    action = resp.get("action")
    raw = action.get("last_synced_at") if isinstance(action, Mapping) else None
    if not raw:
        return None
    text = str(raw).strip()
    return text if _parse_utc_iso_ts(text) is not None else None


def _read_progress_sync_meta(item: Any) -> dict[str, Any]:
    if item is None:
        return {}
    try:
        meta = json.loads(getattr(item, "meta_json", "") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    sync = meta.get("progress_sync")
    return dict(sync) if isinstance(sync, dict) else {}


def _merge_complete_sync_meta(
    resp: Mapping[str, Any] | None,
    base_sync: Mapping[str, Any],
) -> tuple[dict[str, Any], bool, bool]:
    sync_meta = dict(base_sync)
    changed = False
    server_synced = _extract_action_last_synced_at(resp)
    if server_synced and sync_meta.get("server_last_synced_at") != server_synced:
        sync_meta["server_last_synced_at"] = server_synced
        changed = True
    manual_override = _is_manual_override_response(resp)
    if manual_override:
        sync_meta.update(
            {
                "manual_override": True,
                "stopped": True,
                "stop_reason": "manual_override_active",
            }
        )
        changed = True
    return sync_meta, manual_override, changed


def _next_monotonic_observed_at(
    now: float,
    prev_sync: Mapping[str, Any],
    *,
    min_ts: float | None = None,
) -> float:
    ts = float(now)
    last_pushed = prev_sync.get("last_pushed_at")
    if isinstance(last_pushed, (int, float)) and not isinstance(last_pushed, bool):
        ts = max(ts, float(last_pushed) + 0.001)
    server_synced = _parse_utc_iso_ts(prev_sync.get("server_last_synced_at"))
    if server_synced is not None:
        ts = max(ts, server_synced + 0.001)
    if min_ts is not None:
        ts = max(ts, float(min_ts) + 0.001)
    return ts


@dataclass(frozen=True)
class ThinkerWatchConfig:
    enabled: bool = False
    paused: bool = False
    base_url: str = DEFAULT_THINKER_BASE_URL
    worker_id: str = ""
    poll_interval_s: float = 60.0
    lease_seconds: int = 480
    max_organize: int = 5
    max_analyze: int = 3
    max_bead_actions: int = 5
    retry_delay_seconds: int = 60
    max_stage2_retries: int = 5
    use_flash: bool = True
    use_jev: bool = True
    stage1_agy_model: str = MODEL_BRAIN_FAST
    stage1_timeout_s: float = 90.0
    stage2_timeout_s: float = 300.0
    auto_spawn_label: str = "auto-factory"
    sync_dolt: bool = True
    wiki_dir: str = ""
    max_local_candidates: int = 12
    max_thinker_candidates: int = 16
    progress_heartbeat_s: float = DEFAULT_PROGRESS_HEARTBEAT_S
    catalog_sync_interval_s: float = DEFAULT_CATALOG_SYNC_INTERVAL_S

    def resolved_worker_id(self) -> str:
        return _resolve_worker_id(self.worker_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "paused": bool(self.paused),
            "base_url": _normalize_base_url(self.base_url),
            "worker_id": str(self.worker_id or ""),
            "poll_interval_s": float(self.poll_interval_s),
            "lease_seconds": int(self.lease_seconds),
            "max_organize": int(self.max_organize),
            "max_analyze": int(self.max_analyze),
            "max_bead_actions": int(self.max_bead_actions),
            "retry_delay_seconds": int(self.retry_delay_seconds),
            "max_stage2_retries": int(self.max_stage2_retries),
            "use_flash": bool(self.use_flash),
            "use_jev": bool(self.use_jev),
            "stage1_agy_model": str(self.stage1_agy_model or MODEL_BRAIN_FAST),
            "stage1_timeout_s": float(self.stage1_timeout_s),
            "stage2_timeout_s": float(self.stage2_timeout_s),
            "auto_spawn_label": str(self.auto_spawn_label or "auto-factory"),
            "sync_dolt": bool(self.sync_dolt),
            "wiki_dir": str(self.wiki_dir or ""),
            "max_local_candidates": int(self.max_local_candidates),
            "max_thinker_candidates": int(self.max_thinker_candidates),
            "progress_heartbeat_s": float(self.progress_heartbeat_s),
            "catalog_sync_interval_s": float(self.catalog_sync_interval_s),
        }


def default_thinker_watch_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    env_path = os.environ.get(ENV_CONFIG_PATH, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_THINKER_WATCH_CONFIG_PATH


def load_thinker_watch_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> ThinkerWatchConfig:
    environ = os.environ if env is None else env
    path = default_thinker_watch_config_path(config_path)
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    env_url = str(environ.get(ENV_URL) or "").strip()
    base_url = _normalize_base_url(env_url or raw.get("base_url") or DEFAULT_THINKER_BASE_URL)
    paused = bool(raw.get("paused", False))
    env_paused = _parse_bool_env(environ.get(ENV_PAUSED))
    if env_paused is not None:
        paused = env_paused
    stage1_model = str(raw.get("stage1_agy_model") or MODEL_BRAIN_FAST).strip() or MODEL_BRAIN_FAST
    auto_label = str(raw.get("auto_spawn_label") or "auto-factory").strip() or "auto-factory"
    return ThinkerWatchConfig(
        enabled=bool(raw.get("enabled", False)),
        paused=paused,
        base_url=base_url,
        worker_id=str(raw.get("worker_id") or "").strip()[:128],
        poll_interval_s=_clamp_float(raw.get("poll_interval_s"), 60.0, 5.0),
        lease_seconds=_clamp_int(raw.get("lease_seconds"), 480, 30, 3600),
        max_organize=_clamp_int(raw.get("max_organize"), 5, 0, 50),
        max_analyze=_clamp_int(raw.get("max_analyze"), 3, 0, 50),
        max_bead_actions=_clamp_int(raw.get("max_bead_actions"), 5, 0, 50),
        retry_delay_seconds=_clamp_int(raw.get("retry_delay_seconds"), 60, 5, 86400),
        max_stage2_retries=_clamp_int(raw.get("max_stage2_retries"), 5, 1, 20),
        use_flash=bool(raw.get("use_flash", True)),
        use_jev=bool(raw.get("use_jev", True)),
        stage1_agy_model=stage1_model,
        stage1_timeout_s=_clamp_float(raw.get("stage1_timeout_s"), 90.0, 10.0, 600.0),
        stage2_timeout_s=_clamp_float(raw.get("stage2_timeout_s"), 300.0, 10.0, 900.0),
        auto_spawn_label=auto_label,
        sync_dolt=bool(raw.get("sync_dolt", True)),
        wiki_dir=str(raw.get("wiki_dir") or "").strip(),
        max_local_candidates=_clamp_int(raw.get("max_local_candidates"), 12, 0, 50),
        max_thinker_candidates=_clamp_int(raw.get("max_thinker_candidates"), 16, 0, 50),
        progress_heartbeat_s=_clamp_float(
            raw.get("progress_heartbeat_s"), DEFAULT_PROGRESS_HEARTBEAT_S, 0.0, 86400.0
        ),
        catalog_sync_interval_s=_clamp_float(
            raw.get("catalog_sync_interval_s"), DEFAULT_CATALOG_SYNC_INTERVAL_S, 0.0, 86400.0
        ),
    )


def save_thinker_watch_config(
    cfg: ThinkerWatchConfig,
    config_path: str | Path | None = None,
) -> Path:
    path = default_thinker_watch_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def load_thinker_factory_token(
    *,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
) -> str:
    if env is not None:
        from_env = str(env.get(ENV_TOKEN) or "").strip()
        if from_env:
            return from_env
    else:
        from_env = os.environ.get(ENV_TOKEN, "").strip()
        if from_env:
            return from_env
    return read_secure_env_key(ENV_TOKEN, env_path=env_path)


class ThinkerApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class ThinkerApiClient:
    """M2M HTTP client for Thinker `/api/factory/*` authenticated solely by Bearer token."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 30.0,
        transport: Callable[[str, str, dict[str, str], bytes | None, float], Any] | None = None,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        self._token = str(token or "").strip()
        self.timeout_s = max(1.0, float(timeout_s))
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "factory-thinker-watch/1.0",
        }

    def _sanitize_text(self, text: str, max_len: int) -> str:
        msg = str(text or "")
        if self._token:
            msg = msg.replace(self._token, "[REDACTED]")
        return msg[:max_len]

    def _sanitize_error(self, text: str) -> str:
        return self._sanitize_text(text, 1000)

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{path}"
        headers = self._headers()
        body_bytes = None if payload is None else json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        try:
            if self._transport is not None:
                return self._transport(method, url, headers, body_bytes, self.timeout_s)
            return request_json_with_socks_fallback(
                method,
                url,
                headers,
                body_bytes,
                self.timeout_s,
                response_label="Thinker API",
                require_dict=False,
            )
        except ThinkerApiError:
            raise
        except urllib.error.HTTPError as exc:
            raw_body = ""
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            try:
                exc.close()
            except Exception:
                pass
            safe_body = self._sanitize_error(raw_body)
            raise ThinkerApiError(
                f"Thinker {method} {path} failed with HTTP {exc.code}: {safe_body}",
                status_code=exc.code,
                body=safe_body,
            ) from None
        except Exception as exc:
            safe_msg = self._sanitize_error(str(exc))
            raise ThinkerApiError(
                f"Thinker {method} {path} failed ({type(exc).__name__}): {safe_msg}",
                body=safe_msg,
            ) from None

    def get_status(self) -> dict[str, int]:
        res = self._request("GET", "/api/factory/status")
        if not isinstance(res, Mapping):
            raise ThinkerApiError("Thinker GET /api/factory/status returned non-object payload")
        return {str(k): int(v) for k, v in res.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}

    def claim(
        self,
        *,
        worker_id: str,
        max_organize: int = 5,
        max_analyze: int = 3,
        max_bead_actions: int = 5,
        lease_seconds: int | None = 300,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(worker_id),
            "max_organize": _clamp_int(max_organize, 5, 0, 50),
            "max_analyze": _clamp_int(max_analyze, 3, 0, 50),
            "max_bead_actions": _clamp_int(max_bead_actions, 5, 0, 50),
            "lease_seconds": None if lease_seconds is None else _clamp_int(lease_seconds, 300, 30, 3600),
        }
        res = self._request("POST", "/api/factory/claim", payload)
        if not isinstance(res, Mapping):
            raise ThinkerApiError("Thinker POST /api/factory/claim returned non-object payload")
        return dict(res)

    def submit_stage1(
        self,
        thought_id: str,
        *,
        worker_id: str,
        stage1: Mapping[str, Any],
        jev_stage1: Mapping[str, Any] | None = None,
        entry_kind: str | None = None,
        resolved_repo: str | None = None,
        work_mode: str | None = None,
        stage2_model_tier: str | None = None,
        matched_candidate_key: str | None = None,
    ) -> dict[str, Any]:
        tid = urllib.parse.quote(str(thought_id), safe="")
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(worker_id),
            "stage1": dict(stage1),
            "jev_stage1": dict(jev_stage1) if jev_stage1 is not None else None,
            "entry_kind": entry_kind,
            "resolved_repo": resolved_repo,
            "work_mode": work_mode,
            "stage2_model_tier": stage2_model_tier,
            "matched_candidate_key": matched_candidate_key,
        }
        res = self._request("POST", f"/api/factory/thoughts/{tid}/stage1", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def submit_stage2(
        self,
        thought_id: str,
        *,
        worker_id: str,
        stage2: Mapping[str, Any],
        jev_stage2: Mapping[str, Any] | None = None,
        outcome_status: str | None = None,
    ) -> dict[str, Any]:
        tid = urllib.parse.quote(str(thought_id), safe="")
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(worker_id),
            "stage2": dict(stage2),
            "jev_stage2": dict(jev_stage2) if jev_stage2 is not None else None,
            "outcome_status": outcome_status,
        }
        res = self._request("POST", f"/api/factory/thoughts/{tid}/stage2", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def report_fail(
        self,
        thought_id: str,
        *,
        worker_id: str,
        stage: str,
        error: str,
        retryable: bool = True,
        retry_delay_seconds: int = 60,
    ) -> dict[str, Any]:
        tid = urllib.parse.quote(str(thought_id), safe="")
        norm_stage = "analyzing" if stage == "analyzing" else "organizing"
        safe_err = self._sanitize_error(error)[:4000] or "unknown_error"
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(worker_id),
            "stage": norm_stage,
            "error": safe_err,
            "retryable": bool(retryable),
            "retry_delay_seconds": _clamp_int(retry_delay_seconds, 60, 5, 86400),
        }
        res = self._request("POST", f"/api/factory/thoughts/{tid}/fail", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def complete_bead_action(
        self,
        action_id: str,
        *,
        worker_id: str,
        success: bool,
        bead_id: str | None = None,
        repo: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        aid = urllib.parse.quote(str(action_id), safe="")
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(worker_id),
            "success": bool(success),
            "bead_id": bead_id,
            "repo": repo,
            "error": None if error is None else self._sanitize_error(error)[:4000],
        }
        res = self._request("POST", f"/api/factory/bead-actions/{aid}/complete", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def _sanitize_detail_value(self, value: Any, *, depth: int = 0) -> Any:
        if isinstance(value, Mapping):
            if depth >= 4:
                return {}
            return {
                self._sanitize_text(str(k), 128): self._sanitize_detail_value(v, depth=depth + 1)
                for k, v in value.items()
            }
        if isinstance(value, str):
            return self._sanitize_text(value, 2000)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            if depth >= 4:
                return []
            return [self._sanitize_detail_value(v, depth=depth + 1) for v in list(value)[:50]]
        return self._sanitize_text(str(value), 2000)

    def report_bead_action_progress(
        self,
        action_id: str,
        *,
        worker_id: str,
        impl_status: str,
        observed_at: float | str,
        bead_id: Any = _UNSET,
        lane_id: Any = _UNSET,
        pr_url: Any = _UNSET,
        pr_state: Any = _UNSET,
        ci_status: Any = _UNSET,
        commit_sha: Any = _UNSET,
        blocker_reason: Any = _UNSET,
        notes: Any = _UNSET,
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm_status = str(impl_status or "").strip()
        if norm_status not in VALID_BEAD_IMPL_STATUSES:
            raise ValueError(f"Invalid Thinker impl_status: {impl_status!r}")
        if isinstance(observed_at, str):
            parsed_ts = _parse_utc_iso_ts(observed_at)
            if parsed_ts is None:
                raise ValueError(f"Invalid observed_at timestamp: {observed_at!r}")
            obs_iso = _format_utc_iso(parsed_ts)
        else:
            obs_iso = _format_utc_iso(float(observed_at))
        aid = urllib.parse.quote(str(action_id), safe="")
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(self._sanitize_text(str(worker_id or "").strip(), 128)),
            "observed_at": obs_iso,
            "impl_status": norm_status,
        }
        if bead_id is not _UNSET:
            payload["bead_id"] = None if bead_id is None else (self._sanitize_text(str(bead_id).strip(), 128) or None)
        if lane_id is not _UNSET:
            payload["lane_id"] = None if lane_id is None else (self._sanitize_text(str(lane_id).strip(), 128) or None)
        if pr_url is not _UNSET:
            if pr_url is None:
                payload["pr_url"] = None
            else:
                clean_url = _sanitize_http_url(pr_url)
                if clean_url is not None and (not self._token or self._token not in clean_url):
                    payload["pr_url"] = clean_url
        if pr_state is not _UNSET:
            if pr_state is None:
                payload["pr_state"] = None
            else:
                norm_ps = str(pr_state or "").strip().lower()
                if norm_ps in VALID_FORGEJO_PR_STATES:
                    payload["pr_state"] = norm_ps
        if ci_status is not _UNSET:
            if ci_status is None:
                payload["ci_status"] = None
            else:
                norm_ci = str(ci_status or "").strip().lower()
                if norm_ci in VALID_FORGEJO_CI_STATUSES:
                    payload["ci_status"] = norm_ci
        if commit_sha is not _UNSET:
            payload["commit_sha"] = (
                None if commit_sha is None else (self._sanitize_text(str(commit_sha).strip(), 128) or None)
            )
        if blocker_reason is not _UNSET:
            payload["blocker_reason"] = (
                None
                if blocker_reason is None
                else (self._sanitize_text(str(blocker_reason).strip(), 2000) or None)
            )
        if notes is not _UNSET:
            payload["notes"] = None if notes is None else (self._sanitize_text(str(notes).strip(), 10000) or None)
        if detail is not None:
            if not isinstance(detail, Mapping):
                raise ValueError(f"Invalid Thinker progress detail: expected mapping, got {type(detail).__name__}")
            payload["detail"] = self._sanitize_detail_value(detail)
        res = self._request("POST", f"/api/factory/bead-actions/{aid}/progress", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def sync_catalog(
        self,
        *,
        worker_id: str,
        items: Sequence[Mapping[str, Any]],
        observed_at: float | str | None = None,
        replace: bool = True,
        scope: str = "all",
    ) -> dict[str, Any]:
        norm_scope = "worker" if str(scope or "").strip() == "worker" else "all"
        clean_items: list[dict[str, Any]] = []
        for raw in list(items)[:1000]:
            if not isinstance(raw, Mapping):
                continue
            kind = str(raw.get("kind") or "").strip().lower()
            if kind not in ("bead", "lane"):
                continue
            ext_id = self._sanitize_text(str(raw.get("external_id") or "").strip(), 256)
            repo = self._sanitize_text(str(raw.get("repo") or "").strip(), 200)
            if not ext_id or not repo:
                continue
            entry: dict[str, Any] = {
                "kind": kind,
                "external_id": ext_id,
                "repo": repo,
                "title": self._sanitize_text(str(raw.get("title") or "").strip(), 500),
                "status": self._sanitize_text(str(raw.get("status") or "").strip(), 128),
            }
            for key, max_len in (
                ("stage", 128),
                ("bead_id", 128),
                ("lane_id", 128),
                ("commit_sha", 128),
                ("machine", 128),
            ):
                val = str(raw.get(key) or "").strip()
                if val:
                    entry[key] = self._sanitize_text(val, max_len)
            clean_url = _sanitize_http_url(raw.get("pr_url"))
            if clean_url is not None and (not self._token or self._token not in clean_url):
                entry["pr_url"] = clean_url
            upd_ts = _parse_utc_iso_ts(raw.get("updated_at"))
            if upd_ts is not None:
                entry["updated_at"] = _format_utc_iso(upd_ts)
            clean_items.append(entry)
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(self._sanitize_text(str(worker_id or "").strip(), 128)),
            "replace": bool(replace),
            "scope": norm_scope,
            "items": clean_items,
        }
        if observed_at is not None:
            if isinstance(observed_at, str):
                parsed_ts = _parse_utc_iso_ts(observed_at)
                if parsed_ts is not None:
                    payload["observed_at"] = _format_utc_iso(parsed_ts)
            else:
                payload["observed_at"] = _format_utc_iso(float(observed_at))
        res = self._request("POST", "/api/factory/catalog", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def list_sync_requests(self, *, limit: int = 50) -> list[dict[str, Any]]:
        clamped = _clamp_int(limit, 50, 1, 200)
        res = self._request("GET", f"/api/factory/bead-actions/sync-requests?limit={clamped}")
        if not isinstance(res, Sequence) or isinstance(res, (str, bytes)):
            return []
        return [dict(item) for item in res if isinstance(item, Mapping)]

    def ack_bead_action_sync(
        self,
        action_id: str,
        *,
        worker_id: str,
        observed_at: float | str | None = None,
    ) -> dict[str, Any]:
        aid = urllib.parse.quote(str(action_id), safe="")
        payload: dict[str, Any] = {
            "worker_id": _resolve_worker_id(self._sanitize_text(str(worker_id or "").strip(), 128)),
        }
        if observed_at is not None:
            if isinstance(observed_at, str):
                parsed_ts = _parse_utc_iso_ts(observed_at)
                if parsed_ts is not None:
                    payload["observed_at"] = _format_utc_iso(parsed_ts)
            else:
                payload["observed_at"] = _format_utc_iso(float(observed_at))
        res = self._request("POST", f"/api/factory/bead-actions/{aid}/sync-ack", payload)
        return dict(res) if isinstance(res, Mapping) else {}


def _extract_wiki_title_and_summary(path: Path) -> tuple[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return path.stem, ""
    title = path.stem
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == "---":
            continue
        if line.startswith("#") and title == path.stem:
            title = line.lstrip("#").strip() or path.stem
            continue
        lines.append(line)
        if len(lines) >= 4:
            break
    return title[:160], " ".join(lines)[:280]


def _scan_wiki_rw_candidates(
    wiki_dir: Path | None,
    query_tokens: set[str],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    if wiki_dir is None or limit <= 0:
        return []
    try:
        rw_root = (wiki_dir / "RW").resolve()
    except OSError:
        return []
    if not rw_root.is_dir():
        return []

    md_files: list[Path] = []
    for sub in WIKI_RW_SUBDIRS:
        subdir = rw_root / sub
        if not subdir.is_dir():
            continue
        try:
            for p in sorted(subdir.rglob("*.md")):
                if p.is_file():
                    md_files.append(p)
        except OSError:
            continue
    if not md_files:
        index_md = rw_root / "index.md"
        if index_md.is_file():
            md_files.append(index_md)

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for path in md_files:
        try:
            resolved = path.resolve()
            rel = resolved.relative_to(rw_root)
        except (OSError, ValueError):
            continue
        if "RO" in resolved.parts:
            continue
        title, summary = _extract_wiki_title_and_summary(resolved)
        rel_posix = f"RW/{rel.as_posix()}"
        doc_tokens = _tokenize(f"{resolved.stem} {title} {summary}")
        overlap = len(query_tokens & doc_tokens)
        if query_tokens and overlap == 0:
            continue
        score = float(overlap) / max(1.0, float(min(len(query_tokens), 12))) if query_tokens else 0.0
        key = f"wiki:{rel_posix}"
        scored.append(
            (
                score,
                key,
                {
                    "key": key,
                    "source_kind": "wiki",
                    "source_id": rel_posix,
                    "title": title,
                    "summary": summary,
                    "repo": None,
                    "status": "wiki",
                    "score": round(score, 4),
                },
            )
        )
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _scan_bead_candidates(
    repos: Sequence[Path],
    query_tokens: set[str],
    *,
    list_open_beads_fn: Callable[..., tuple[list[Any], str | None]],
    limit: int,
) -> list[dict[str, Any]]:
    if not repos or limit <= 0:
        return []
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for repo_path in repos:
        try:
            issues, err = list_open_beads_fn(repo_path)
        except Exception:
            continue
        if err or not issues:
            continue
        repo_name = repo_path.name
        for issue in issues:
            issue_id = str(getattr(issue, "id", "") or "").strip()
            title = str(getattr(issue, "title", "") or "").strip()
            if not issue_id or not title:
                continue
            status = str(getattr(issue, "status", "") or "open").strip()
            issue_type = str(getattr(issue, "issue_type", "") or "").strip()
            labels = list(getattr(issue, "labels", ()) or ())
            summary_parts = [p for p in (issue_type, ", ".join(str(x) for x in labels if x)) if p]
            summary = " | ".join(summary_parts)[:240]
            doc_tokens = _tokenize(f"{issue_id} {repo_name} {title} {summary}")
            overlap = len(query_tokens & doc_tokens)
            if query_tokens and overlap == 0:
                continue
            score = float(overlap) / max(1.0, float(min(len(query_tokens), 12))) if query_tokens else 0.0
            key = f"bead:{repo_name}:{issue_id}"
            scored.append(
                (
                    score,
                    key,
                    {
                        "key": key,
                        "source_kind": "bead",
                        "source_id": issue_id,
                        "title": title[:160],
                        "summary": summary,
                        "repo": repo_name,
                        "status": status,
                        "score": round(score, 4),
                    },
                )
            )
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def gather_local_candidates(
    query_text: str,
    *,
    wiki_dir: Path | None,
    repos: Sequence[Path],
    list_open_beads_fn: Callable[..., tuple[list[Any], str | None]] | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    query_tokens = _tokenize(query_text)
    wiki_limit = max(1, limit // 2) if repos else limit
    bead_limit = max(1, limit - wiki_limit) if wiki_dir is not None else limit
    wiki_items = _scan_wiki_rw_candidates(wiki_dir, query_tokens, limit=wiki_limit)
    bead_items = _scan_bead_candidates(
        repos,
        query_tokens,
        list_open_beads_fn=list_open_beads_fn or list_open_beads,
        limit=bead_limit,
    )
    combined = wiki_items + bead_items
    combined.sort(key=lambda item: (-(float(item.get("score") or 0.0)), str(item.get("key") or "")))
    return combined[:limit]


def merge_candidates(
    thinker_candidates: Sequence[Mapping[str, Any]],
    local_candidates: Sequence[Mapping[str, Any]],
    *,
    max_thinker: int = 16,
    max_local: int = 12,
) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    t_count = 0
    for item in thinker_candidates:
        if t_count >= max_thinker:
            break
        key = str(item.get("key") or "").strip()
        if not key or key in merged:
            continue
        merged[key] = dict(item)
        t_count += 1
    l_count = 0
    for item in local_candidates:
        if l_count >= max_local:
            break
        key = str(item.get("key") or "").strip()
        if not key or key in merged:
            continue
        merged[key] = dict(item)
        l_count += 1
    return merged


def _build_stage1_settings() -> str:
    return json.dumps(
        {
            "permissions": {
                "deny": ["write_file(*)", "command(*)", "mcp(*)"],
                "allow": [],
            }
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _build_stage2_settings(
    *,
    wiki_dir: Path | None,
    resolved_repo_path: Path | None,
) -> str:
    allow: list[str] = []
    trusted: list[str] = []
    if wiki_dir is not None:
        try:
            rw_root = (wiki_dir / "RW").resolve()
            if rw_root.is_dir() and "RO" not in rw_root.parts:
                allow.append(f"read_file({rw_root})")
        except OSError:
            pass
    if resolved_repo_path is not None:
        try:
            repo_res = resolved_repo_path.resolve()
            if repo_res.is_dir():
                allow.append(f"read_file({repo_res})")
                trusted.append(str(repo_res))
        except OSError:
            pass
    doc: dict[str, Any] = {
        "permissions": {
            "deny": ["write_file(*)", "command(*)", "mcp(*)"],
            "allow": allow,
        }
    }
    if trusted:
        doc["trustedWorkspaces"] = trusted
    return json.dumps(doc, ensure_ascii=False, sort_keys=True)


def _prepare_isolated_agy_home(iso_home: Path, *, real_home: Path | None = None) -> None:
    """Create an isolated HOME containing only AGY auth/state (omitting ~/.gemini/config)."""
    prepare_isolated_agy_home(iso_home, real_home=real_home)


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.communicate(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=2.0)
    except Exception:
        pass


def _default_agy_runner(
    prompt: str,
    *,
    model: str,
    settings_json: str,
    timeout_s: float,
    cwd: Path | None = None,
    env_path: Path | None = None,
) -> tuple[int, str, str]:
    cmd = [
        "agy",
        *agy_model_args(model),
        "--no-server",
        "--settings",
        settings_json,
        "--disable-slash-commands",
        "--output-format",
        "stream-json",
        "--print",
        prompt,
    ]
    env = _cleanup_audit_env(env_path=env_path)
    env.pop(ENV_TOKEN, None)
    with tempfile.TemporaryDirectory(prefix="factory-thinker-agy-home-") as iso_home_str:
        iso_home = Path(iso_home_str)
        _prepare_isolated_agy_home(iso_home)
        env["HOME"] = str(iso_home)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return 127, "", f"agy executable not found: {exc}"
        except OSError as exc:
            return 126, "", f"agy failed to start: {exc}"
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return int(proc.returncode or 0), str(stdout or ""), str(stderr or "")
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc)
            return 124, "", f"agy timed out after {timeout_s}s"


def _coerce_stage1(parsed: Mapping[str, Any], *, model_used: str) -> dict[str, Any] | None:
    clean_markdown = str(parsed.get("clean_markdown") or "").strip()
    if not clean_markdown:
        return None
    title = str(parsed.get("title") or "").strip()[:200]
    if not title:
        first_line = clean_markdown.splitlines()[0].lstrip("#").strip()
        title = first_line[:120] or "Untitled thought"
    summary = str(parsed.get("summary") or "").strip()[:600]
    language = str(parsed.get("language") or "auto").strip()[:32] or "auto"
    raw_points = parsed.get("extracted_points")
    extracted_points = (
        [str(p).strip() for p in raw_points if str(p).strip()][:30]
        if isinstance(raw_points, Sequence) and not isinstance(raw_points, (str, bytes))
        else []
    )
    raw_fixes = parsed.get("spoiled_words_fixed")
    spoiled_words_fixed: list[dict[str, str]] = []
    if isinstance(raw_fixes, Sequence) and not isinstance(raw_fixes, (str, bytes)):
        for item in raw_fixes[:50]:
            if not isinstance(item, Mapping):
                continue
            heard = str(item.get("heard") or "").strip()
            fixed = str(item.get("fixed") or "").strip()
            if not heard or not fixed:
                continue
            spoiled_words_fixed.append(
                {
                    "heard": heard[:200],
                    "fixed": fixed[:200],
                    "reason": str(item.get("reason") or "").strip()[:300],
                }
            )
    raw_tags = parsed.get("tags")
    tags = (
        [str(t).strip()[:64] for t in raw_tags if str(t).strip()][:20]
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes))
        else []
    )
    return {
        "title": title,
        "clean_markdown": clean_markdown,
        "summary": summary,
        "language": language,
        "extracted_points": extracted_points,
        "spoiled_words_fixed": spoiled_words_fixed,
        "tags": tags,
        "model_used": str(parsed.get("model_used") or model_used or "").strip()[:120],
    }


def _coerce_stage2(parsed: Mapping[str, Any], *, model_used: str) -> dict[str, Any] | None:
    analysis_markdown = str(parsed.get("analysis_markdown") or "").strip()
    if not analysis_markdown:
        return None
    verdict_type = str(parsed.get("verdict_type") or "").strip()
    if verdict_type not in THINKER_STAGE2_VERDICTS:
        verdict_type = "organized_insight"
    summary = str(parsed.get("summary") or "").strip()[:1000]
    options: list[dict[str, Any]] = []
    raw_opts = parsed.get("options")
    if isinstance(raw_opts, Sequence) and not isinstance(raw_opts, (str, bytes)):
        for item in raw_opts[:12]:
            if not isinstance(item, Mapping):
                continue
            options.append(
                {
                    "title": str(item.get("title") or "").strip()[:200],
                    "description": str(item.get("description") or "").strip()[:1000],
                    "recommended": bool(item.get("recommended", False)),
                    "pros": [str(x).strip()[:240] for x in (item.get("pros") or []) if str(x).strip()][:10]
                    if isinstance(item.get("pros"), Sequence) and not isinstance(item.get("pros"), (str, bytes))
                    else [],
                    "cons": [str(x).strip()[:240] for x in (item.get("cons") or []) if str(x).strip()][:10]
                    if isinstance(item.get("cons"), Sequence) and not isinstance(item.get("cons"), (str, bytes))
                    else [],
                    "effort": str(item.get("effort") or "").strip()[:64],
                }
            )
    existing_matches: list[dict[str, Any]] = []
    raw_matches = parsed.get("existing_matches")
    if isinstance(raw_matches, Sequence) and not isinstance(raw_matches, (str, bytes)):
        for item in raw_matches[:20]:
            if not isinstance(item, Mapping):
                continue
            sk = str(item.get("source_kind") or "wiki").strip()
            if sk not in VALID_CANDIDATE_SOURCE_KINDS:
                sk = "wiki"
            repo_val = str(item.get("repo") or "").strip() or None
            url_val = str(item.get("url_or_path") or "").strip() or None
            existing_matches.append(
                {
                    "source_kind": sk,
                    "source_id": str(item.get("source_id") or "").strip()[:240],
                    "title": str(item.get("title") or "").strip()[:240],
                    "summary": str(item.get("summary") or "").strip()[:600],
                    "repo": repo_val,
                    "url_or_path": url_val,
                    "conflicts": bool(item.get("conflicts", False)),
                }
            )
    recommended_bead: dict[str, Any] | None = None
    raw_bead = parsed.get("recommended_bead")
    if isinstance(raw_bead, Mapping):
        b_title = str(raw_bead.get("title") or "").strip()[:240]
        if b_title:
            b_type = str(raw_bead.get("issue_type") or "task").strip()
            if b_type not in VALID_ISSUE_TYPES:
                b_type = "task"
            recommended_bead = {
                "repo": str(raw_bead.get("repo") or "").strip()[:120],
                "title": b_title,
                "description": str(raw_bead.get("description") or "").strip()[:4000],
                "issue_type": b_type,
                "priority": _clamp_int(raw_bead.get("priority"), 2, 0, 4),
            }
    raw_stmt = parsed.get("decision_statement")
    decision_statement = str(raw_stmt).strip()[:1000] if raw_stmt is not None and str(raw_stmt).strip() else None
    return {
        "verdict_type": verdict_type,
        "summary": summary,
        "analysis_markdown": analysis_markdown,
        "options": options,
        "existing_matches": existing_matches,
        "recommended_bead": recommended_bead,
        "decision_statement": decision_statement,
        "model_used": str(parsed.get("model_used") or model_used or "").strip()[:120],
    }


def _stage1_prompts(thought: Mapping[str, Any]) -> tuple[str, str]:
    system_prompt = (
        "You clean and organize raw voice/text notes while strictly preserving the author's original language "
        "(Russian, English, or mixed — DO NOT translate). Remove spoken filler words, fix obvious ASR/speech-to-text "
        "spoiled words using context, and record every corrected word in `spoiled_words_fixed`. Never invent facts. "
        "Respond ONLY with a single JSON object matching keys: "
        "`title` (string), `clean_markdown` (string), `summary` (string), `language` (string), "
        "`extracted_points` (list of strings), `spoiled_words_fixed` (list of {heard, fixed, reason}), "
        "`tags` (list of strings)."
    )
    user_payload = {
        "raw_text": str(thought.get("raw_text") or ""),
        "input_source": str(thought.get("input_source") or "text"),
        "user_kind_hint": str(thought.get("user_kind_hint") or "auto"),
        "pinned_repo": thought.get("pinned_repo"),
        "existing_tags": list(thought.get("tags") or []),
    }
    return system_prompt, json.dumps(user_payload, ensure_ascii=False)


def _stage2_prompt(
    thought: Mapping[str, Any],
    candidates: Mapping[str, Mapping[str, Any]],
    *,
    wiki_dir: Path | None,
    resolved_repo_path: Path | None,
    freshness_notes: Sequence[str] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "thought": {
            "id": str(thought.get("id") or ""),
            "title": str(thought.get("title") or ""),
            "entry_kind": str(thought.get("entry_kind") or "thought"),
            "work_mode": str(thought.get("work_mode") or "idea_and_solution"),
            "resolved_repo": thought.get("resolved_repo"),
            "matched_candidate_key": thought.get("matched_candidate_key"),
            "summary": str(thought.get("summary") or ""),
            "clean_markdown": str(thought.get("clean_markdown") or ""),
            "raw_text": str(thought.get("raw_text") or "")[:3000],
            "tags": list(thought.get("tags") or []),
        },
        "candidates": list(candidates.values()),
        "readable_roots": {
            "wiki_rw": str((wiki_dir / "RW").resolve()) if wiki_dir is not None and (wiki_dir / "RW").is_dir() else None,
            "repo": str(resolved_repo_path.resolve()) if resolved_repo_path is not None and resolved_repo_path.is_dir() else None,
        },
    }
    clean_notes = [str(n).strip() for n in (freshness_notes or ()) if str(n or "").strip()]
    if clean_notes:
        payload["freshness_notes"] = clean_notes
    return (
        "Read-only analysis task (single-agent headless mode). Do NOT edit files, run shell commands, "
        "spawn subagents, or call MCP tools. Never read any `RO/` directory. "
        "Stay within a tight read budget: use at most 4 targeted `read_file` calls on the most relevant "
        "candidate wiki pages or repo files (never read `RW/index.md` or multi-thousand-line files "
        "end-to-end; use narrow line ranges if inspecting large files), then synthesize and output "
        "your JSON response promptly. "
        "Analyze the Thinker entry according to `work_mode` in the author's original language (RU/EN/mixed). "
        "Cite matching wiki paths, open bead IDs, prior decisions, or repo files accurately in `existing_matches`. "
        "Respond ONLY with a single JSON object containing keys: "
        "`verdict_type` ('already_decided'|'needs_decision'|'ready_for_action'|'organized_insight'), "
        "`summary` (string), `analysis_markdown` (string), "
        "`options` (list of {title, description, recommended, pros, cons, effort}), "
        "`existing_matches` (list of {source_kind, source_id, title, summary, repo, url_or_path, conflicts}), "
        "`recommended_bead` (null or {repo, title, description, issue_type, priority}), "
        "`decision_statement` (string or null).\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def _parse_agy_output(stdout: str) -> dict[str, Any]:
    parsed = parse_agy_stream_json(stdout.splitlines(), {})
    text = str(parsed.get("assistant_text") or "").strip() or stdout.strip()
    model = str(parsed.get("model") or "").strip()
    if model == "unknown":
        model = ""
    usage = parsed.get("usage")
    return {
        "text": text,
        "model": model,
        "usage": dict(usage) if isinstance(usage, Mapping) else None,
        "api_calls": int(parsed.get("api_calls") or 0),
        "conversation_id": str(parsed.get("conversation_id") or "").strip(),
    }


def _extract_agy_text(stdout: str) -> tuple[str, str]:
    parsed = _parse_agy_output(stdout)
    return str(parsed["text"]), str(parsed["model"])


class ThinkerWatcher:
    """Polls Thinker M2M API and runs Stage 1 -> Gate 1 -> Stage 2 -> Gate 2 -> Bead execution."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        config_path: str | Path | None = None,
        api_client: ThinkerApiClient | None = None,
        flash_router: FlashRouter | None = None,
        jev_router: FactoryJevRouter | None = None,
        agy_runner: Callable[..., tuple[int, str, str]] | None = None,
        list_open_beads_fn: Callable[..., tuple[list[Any], str | None]] | None = None,
        discover_repos_fn: Callable[[], list[Path]] | None = None,
        file_bead_fn: Callable[..., dict[str, Any]] | None = None,
        bead_state_fn: Callable[[Path, str], tuple[str | None, str]] | None = None,
        close_bead_fn: Callable[..., dict[str, Any]] | None = None,
        wiki_dir: str | Path | None = None,
        fleet_snapshots_fn: Callable[[], Sequence[Any]] | None = None,
        home_dir: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        env_path: Path | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.ledger = ledger
        self.config_path = config_path
        self._explicit_api_client = api_client
        self._explicit_flash_router = flash_router
        self._explicit_jev_router = jev_router
        self._agy_runner = agy_runner
        self._uses_default_list_open_beads = list_open_beads_fn is None
        self._list_open_beads = list_open_beads_fn or list_open_beads
        self._discover_repos = discover_repos_fn or discover_local_bead_repos
        self._uses_default_file_bead = file_bead_fn is None
        self._file_bead = file_bead_fn or file_bead
        self._bead_state_fn = bead_state_fn or _lookup_local_bead_state
        self._close_bead = close_bead_fn or close_bead
        self._explicit_wiki_dir = Path(wiki_dir).expanduser() if wiki_dir is not None else None
        self._fleet_snapshots_fn = fleet_snapshots_fn
        self._home_dir = Path(home_dir).expanduser() if home_dir is not None else None
        self._env = env
        self._env_path = env_path
        self.now_fn = now_fn or time.time
        self._last_poll_at: float = 0.0
        self._last_catalog_hash: str = ""
        self._last_catalog_pushed_at: float = 0.0
        self._catalog_unsupported: bool = False

    def _resolve_wiki_dir(self, cfg: ThinkerWatchConfig) -> Path | None:
        if self._explicit_wiki_dir is not None:
            return self._explicit_wiki_dir
        if cfg.wiki_dir:
            return Path(cfg.wiki_dir).expanduser()
        try:
            return resolve_wiki_dir()
        except Exception:
            return None

    def _get_api_client(self, cfg: ThinkerWatchConfig) -> ThinkerApiClient | None:
        if self._explicit_api_client is not None:
            return self._explicit_api_client
        token = load_thinker_factory_token(env=self._env, env_path=self._env_path)
        if not token:
            return None
        return ThinkerApiClient(cfg.base_url, token)

    def _get_flash_router(self) -> FlashRouter:
        if self._explicit_flash_router is not None:
            return self._explicit_flash_router
        return FlashRouter(providers=load_flash_providers_from_config(None), ledger=self.ledger)

    def _get_jev_router(self) -> FactoryJevRouter:
        if self._explicit_jev_router is not None:
            return self._explicit_jev_router
        return FactoryJevRouter(env_path=self._env_path)

    def _run_agy(
        self,
        prompt: str,
        *,
        model: str,
        settings_json: str,
        timeout_s: float,
        cwd: Path | None = None,
    ) -> tuple[int, str, str]:
        if self._agy_runner is not None:
            return self._agy_runner(prompt, model=model, settings_json=settings_json, timeout_s=timeout_s, cwd=cwd)
        return _default_agy_runner(
            prompt,
            model=model,
            settings_json=settings_json,
            timeout_s=timeout_s,
            cwd=cwd,
            env_path=self._env_path,
        )

    def _record_agy_token_usage(
        self,
        *,
        scope: str,
        role: str,
        model: str,
        thought_id: str,
        parsed_stream: Mapping[str, Any],
    ) -> None:
        if self.ledger is None or getattr(self.ledger, "read_only", False):
            return
        usage = parsed_stream.get("usage")
        if not isinstance(usage, Mapping) or not usage:
            return
        input_tokens = int(usage.get("input_tokens") or 0)
        cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
        cache_write_tokens = int(usage.get("cache_write_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        reasoning_tokens = int(usage.get("reasoning_tokens") or 0)
        if not (input_tokens or cache_read_tokens or cache_write_tokens or output_tokens or reasoning_tokens):
            return
        conv_id = str(parsed_stream.get("conversation_id") or "").strip()
        session_id = conv_id or f"{role}:{thought_id or 'unknown'}"
        api_calls = max(1, int(parsed_stream.get("api_calls") or 1))
        try:
            self.ledger.record_token_usage(
                lane_id="",
                scope=scope,
                runtime="agy",
                role=role,
                model=model or "unknown",
                session_id=session_id,
                status="observed",
                input_tokens=input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens,
                api_calls=api_calls,
                cost_usd=None,
                source="agy_stream_json",
            )
        except Exception:
            return

    def _run_stage1_organizer(self, thought: Mapping[str, Any], cfg: ThinkerWatchConfig) -> tuple[dict[str, Any] | None, str]:
        system_prompt, user_prompt = _stage1_prompts(thought)
        errors: list[str] = []
        if cfg.use_flash:
            try:
                router = self._get_flash_router()
                res = router.chat_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    session_prefix="factory-thinker-stage1",
                    temperature=0.0,
                    role="thinker_stage1",
                    scope="stage1_organize",
                )
                if getattr(res, "ok", False) and isinstance(getattr(res, "parsed", None), Mapping):
                    provider = str(getattr(res, "provider", "") or "")
                    resp_model = str(getattr(res, "model", "") or "")
                    model_used = f"{provider}/{resp_model}" if provider and "/" not in resp_model else resp_model
                    coerced = _coerce_stage1(res.parsed, model_used=model_used)
                    if coerced is not None:
                        return coerced, ""
                    errors.append("flash_empty_clean_markdown")
                else:
                    errors.append(f"flash_failed:{getattr(res, 'error', '') or 'not_ok'}")
            except Exception as exc:
                errors.append(f"flash_error:{type(exc).__name__}")

        agy_prompt = f"{system_prompt}\n\nInput JSON:\n{user_prompt}"
        rc, stdout, stderr = self._run_agy(
            agy_prompt,
            model=cfg.stage1_agy_model,
            settings_json=_build_stage1_settings(),
            timeout_s=cfg.stage1_timeout_s,
        )
        parsed_stream = _parse_agy_output(stdout) if stdout.strip() else {"text": "", "model": "", "usage": None, "api_calls": 0, "conversation_id": ""}
        resp_model = str(parsed_stream["model"])
        self._record_agy_token_usage(
            scope="stage1_organize",
            role="thinker_stage1",
            model=resp_model or cfg.stage1_agy_model,
            thought_id=str(thought.get("id") or "").strip(),
            parsed_stream=parsed_stream,
        )
        if rc != 0:
            errors.append(f"agy_rc_{rc}:{stderr.strip()[:240]}")
            return None, "; ".join(errors)
        text = str(parsed_stream["text"])
        parsed = _extract_json_object(text)
        if parsed is None:
            errors.append("agy_invalid_json")
            return None, "; ".join(errors)
        coerced = _coerce_stage1(parsed, model_used=resp_model or cfg.stage1_agy_model)
        if coerced is None:
            errors.append("agy_empty_clean_markdown")
            return None, "; ".join(errors)
        return coerced, ""

    def _safe_discover_repos(self) -> list[Path]:
        try:
            repos = list(self._discover_repos())
        except Exception:
            return []
        return [Path(r) for r in repos if Path(r).is_dir()]

    def _process_organize_item(
        self,
        thought: Mapping[str, Any],
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
        wiki_dir: Path | None,
    ) -> dict[str, Any]:
        thought_id = str(thought.get("id") or "").strip()
        item_key = f"thought:{thought_id}"
        now = float(self.now_fn())
        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="thought",
            thought_id=thought_id,
            stage="organizing",
            status="in_progress",
            increment_attempts=True,
            now=now,
        )
        stage1, err = self._run_stage1_organizer(thought, cfg)
        if stage1 is None:
            client.report_fail(
                thought_id,
                worker_id=worker_id,
                stage="organizing",
                error=err or "stage1_failed",
                retryable=True,
                retry_delay_seconds=cfg.retry_delay_seconds,
            )
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err or "stage1_failed",
                stage="organizing",
                increment_attempts=False,
                now=now,
            )
            return {"thought_id": thought_id, "ok": False, "error": err}

        query_text = " ".join(
            [
                str(stage1.get("title") or ""),
                str(stage1.get("summary") or ""),
                str(stage1.get("clean_markdown") or ""),
                str(thought.get("raw_text") or ""),
            ]
        )
        thinker_cands = list(thought.get("candidates") or []) if isinstance(thought.get("candidates"), Sequence) else []
        local_cands = gather_local_candidates(
            query_text,
            wiki_dir=wiki_dir,
            repos=repos,
            list_open_beads_fn=self._list_open_beads,
            limit=cfg.max_local_candidates,
        )
        merged_cands = merge_candidates(
            thinker_cands,
            local_cands,
            max_thinker=cfg.max_thinker_candidates,
            max_local=cfg.max_local_candidates,
        )
        known_repos = sorted({p.name for p in repos})
        user_kind_hint = str(thought.get("user_kind_hint") or "auto").strip().lower()
        pinned_repo = str(thought.get("pinned_repo") or "").strip() or None

        jev_stage1: dict[str, Any] | None = None
        if cfg.use_jev:
            jev_res = self._get_jev_router().gate13_thinker_stage1(
                thought_id=thought_id,
                title=str(stage1.get("title") or ""),
                clean_markdown=str(stage1.get("clean_markdown") or ""),
                raw_text=str(thought.get("raw_text") or ""),
                summary=str(stage1.get("summary") or ""),
                tags=list(stage1.get("tags") or []),
                user_kind_hint=user_kind_hint,
                pinned_repo=pinned_repo,
                candidates=merged_cands,
                known_repos=known_repos,
                active_override=True,
            )
            dec = jev_res.decision
            jev_stage1 = dec.get("jev_record")
            entry_kind = str(dec.get("entry_kind") or "thought")
            resolved_repo = dec.get("resolved_repo")
            work_mode = str(dec.get("work_mode") or "idea_and_solution")
            stage2_model_tier = str(dec.get("stage2_model_tier") or MODEL_BRAIN_STANDARD)
            matched_candidate_key = dec.get("matched_item_key")
        else:
            entry_kind = user_kind_hint if user_kind_hint in THINKER_ENTRY_KINDS else "thought"
            resolved_repo = pinned_repo
            work_mode = "idea_and_solution"
            stage2_model_tier = MODEL_BRAIN_STANDARD
            matched_candidate_key = None

        client.submit_stage1(
            thought_id,
            worker_id=worker_id,
            stage1=stage1,
            jev_stage1=jev_stage1,
            entry_kind=entry_kind,
            resolved_repo=resolved_repo,
            work_mode=work_mode,
            stage2_model_tier=stage2_model_tier,
            matched_candidate_key=matched_candidate_key,
        )
        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="thought",
            thought_id=thought_id,
            stage="organized",
            status="pending",
            entry_kind=entry_kind,
            work_mode=work_mode,
            stage2_model_tier=stage2_model_tier,
            resolved_repo=str(resolved_repo or ""),
            matched_candidate_key=str(matched_candidate_key or ""),
            now=now,
            meta={"stage1_model": stage1.get("model_used", ""), "candidates_count": len(merged_cands)},
        )
        return {
            "thought_id": thought_id,
            "ok": True,
            "entry_kind": entry_kind,
            "resolved_repo": resolved_repo,
            "work_mode": work_mode,
            "stage2_model_tier": stage2_model_tier,
            "matched_candidate_key": matched_candidate_key,
        }

    def _record_freshness_fallback(
        self,
        *,
        scope: str,
        path: Path,
        resolution: Any,
        thought_id: str = "",
    ) -> str:
        note = str(getattr(resolution, "warning", "") or f"offline fallback for {scope} at {path}")
        if (
            self.ledger is not None
            and not getattr(self.ledger, "read_only", False)
            and hasattr(self.ledger, "record_event")
        ):
            self.ledger.record_event(
                "thinker_freshness_fallback",
                {
                    "scope": scope,
                    "path": str(path),
                    "thought_id": thought_id,
                    "base_ref": str(getattr(resolution, "base_ref", "")),
                    "base_sha": str(getattr(resolution, "base_sha", "")),
                    "source": str(getattr(resolution, "source", "")),
                    "fetch_error": str(getattr(resolution, "fetch_error", "")),
                    "primary_behind_count": getattr(resolution, "primary_behind_count", None),
                    "primary_dirty": bool(getattr(resolution, "primary_dirty", False)),
                    "warning": note,
                },
            )
        return note

    def _process_analyze_item(
        self,
        bundle: Mapping[str, Any],
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
        wiki_dir: Path | None,
        wiki_freshness_note: str = "",
        wiki_freshness_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        thought = bundle.get("thought") if isinstance(bundle.get("thought"), Mapping) else {}
        thought_id = str(thought.get("id") or "").strip()
        item_key = f"thought:{thought_id}"
        now = float(self.now_fn())
        raw_tier = str(thought.get("stage2_model_tier") or MODEL_BRAIN_STANDARD).strip()
        model_tier = raw_tier if raw_tier in VALID_STAGE2_MODEL_TIERS else MODEL_BRAIN_STANDARD

        prev_item = self.ledger.get_thinker_watch_item(item_key)
        prior_retries = _clamp_int(thought.get("retry_count"), 0, 0, 100)
        prior_error = str(
            thought.get("last_error") or (prev_item.last_error if prev_item is not None else "") or ""
        )
        effective_model = model_tier
        if effective_model != MODEL_BRAIN_FAST and prior_retries >= 1 and "agy_rc_124" in prior_error:
            effective_model = MODEL_BRAIN_FAST

        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="thought",
            thought_id=thought_id,
            stage="analyzing",
            status="in_progress",
            stage2_model_tier=effective_model,
            increment_attempts=True,
            now=now,
        )

        thinker_cands = list(bundle.get("candidates") or []) if isinstance(bundle.get("candidates"), Sequence) else []
        query_text = " ".join(
            [
                str(thought.get("title") or ""),
                str(thought.get("summary") or ""),
                str(thought.get("clean_markdown") or ""),
                str(thought.get("raw_text") or ""),
            ]
        )
        local_cands = gather_local_candidates(
            query_text,
            wiki_dir=wiki_dir,
            repos=repos,
            list_open_beads_fn=self._list_open_beads,
            limit=cfg.max_local_candidates,
        )
        merged_cands = merge_candidates(
            thinker_cands,
            local_cands,
            max_thinker=cfg.max_thinker_candidates,
            max_local=cfg.max_local_candidates,
        )

        resolved_repo_name = str(thought.get("resolved_repo") or "").strip()
        resolved_repo_path = _resolve_repo_for_analyze(resolved_repo_name, repos)
        freshness_notes: list[str] = []
        freshness_meta: dict[str, Any] = {}
        if wiki_freshness_note:
            freshness_notes.append(f"wiki: {wiki_freshness_note}")
        if wiki_freshness_meta:
            freshness_meta["wiki"] = dict(wiki_freshness_meta)

        with contextlib.ExitStack() as stack:
            effective_repo_path = resolved_repo_path
            if resolved_repo_path is not None:
                effective_repo_path, repo_res = stack.enter_context(
                    ephemeral_origin_worktree(resolved_repo_path, prefix="factory-thinker-repo-")
                )
                if repo_res is not None:
                    freshness_meta["repo"] = {
                        "source": repo_res.source,
                        "base_ref": repo_res.base_ref,
                        "base_sha": repo_res.base_sha,
                        "fetch_ok": repo_res.fetch_ok,
                        "fallback_used": repo_res.fallback_used,
                        "primary_behind_count": repo_res.primary_behind_count,
                        "primary_dirty": repo_res.primary_dirty,
                    }
                    if (repo_res.fetch_attempted and repo_res.fetch_ok is False) or repo_res.source == "primary_fallback":
                        note = self._record_freshness_fallback(
                            scope="repo",
                            path=resolved_repo_path,
                            resolution=repo_res,
                            thought_id=thought_id,
                        )
                        freshness_notes.append(f"repo({resolved_repo_name or resolved_repo_path.name}): {note}")
            settings_json = _build_stage2_settings(wiki_dir=wiki_dir, resolved_repo_path=effective_repo_path)
            prompt = _stage2_prompt(
                thought,
                merged_cands,
                wiki_dir=wiki_dir,
                resolved_repo_path=effective_repo_path,
                freshness_notes=freshness_notes,
            )

            rc, stdout, stderr = self._run_agy(
                prompt,
                model=effective_model,
                settings_json=settings_json,
                timeout_s=cfg.stage2_timeout_s,
                cwd=effective_repo_path,
            )
        parsed_stream = _parse_agy_output(stdout) if stdout.strip() else {"text": "", "model": "", "usage": None, "api_calls": 0, "conversation_id": ""}
        resp_model = str(parsed_stream["model"])
        self._record_agy_token_usage(
            scope="stage2_analyze",
            role="thinker_stage2",
            model=resp_model or effective_model,
            thought_id=thought_id,
            parsed_stream=parsed_stream,
        )
        next_retryable = (prior_retries + 1) < cfg.max_stage2_retries
        next_retry_delay = min(cfg.retry_delay_seconds * (2 ** min(prior_retries, 4)), 1800)
        if rc != 0:
            err = f"agy_rc_{rc}:{stderr.strip()[:400]}"
            client.report_fail(
                thought_id,
                worker_id=worker_id,
                stage="analyzing",
                error=err,
                retryable=next_retryable,
                retry_delay_seconds=next_retry_delay,
            )
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="analyzing",
                increment_attempts=False,
                now=now,
            )
            return {"thought_id": thought_id, "ok": False, "error": err}

        text = str(parsed_stream["text"])
        parsed = _extract_json_object(text)
        stage2 = _coerce_stage2(parsed, model_used=resp_model or effective_model) if parsed is not None else None
        if stage2 is None:
            err = "stage2_invalid_json"
            client.report_fail(
                thought_id,
                worker_id=worker_id,
                stage="analyzing",
                error=err,
                retryable=next_retryable,
                retry_delay_seconds=next_retry_delay,
            )
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="analyzing",
                increment_attempts=False,
                now=now,
            )
            return {"thought_id": thought_id, "ok": False, "error": err}

        jev_stage2: dict[str, Any] | None = None
        if cfg.use_jev:
            jev_res = self._get_jev_router().gate14_thinker_stage2(
                thought_id=thought_id,
                title=str(thought.get("title") or ""),
                clean_markdown=str(thought.get("clean_markdown") or ""),
                stage2=stage2,
                active_override=True,
            )
            dec = jev_res.decision
            jev_stage2 = dec.get("jev_record")
            outcome_status = str(dec.get("outcome_status") or stage2["verdict_type"])
        else:
            outcome_status = str(stage2["verdict_type"])

        client.submit_stage2(
            thought_id,
            worker_id=worker_id,
            stage2=stage2,
            jev_stage2=jev_stage2,
            outcome_status=outcome_status,
        )
        meta_update: dict[str, Any] = {"stage2_model": stage2.get("model_used", ""), "model_tier": model_tier}
        if freshness_meta:
            meta_update["freshness"] = freshness_meta
        self.ledger.mark_thinker_watch_completed(
            item_key,
            stage="completed",
            outcome_status=outcome_status,
            resolved_repo=resolved_repo_name,
            now=now,
            meta_update=meta_update,
        )
        return {
            "thought_id": thought_id,
            "ok": True,
            "outcome_status": outcome_status,
            "model_tier": model_tier,
        }

    def _persist_progress_sync(self, item: Any, sync_state: Mapping[str, Any]) -> None:
        self.ledger.upsert_thinker_watch_item(
            item.item_key,
            item_type=item.item_type,
            thought_id=item.thought_id,
            action_id=item.action_id,
            stage=item.stage,
            status=item.status,
            resolved_repo=item.resolved_repo,
            bead_id=item.bead_id,
            increment_attempts=False,
            now=item.last_seen_at,
            meta={"progress_sync": dict(sync_state)},
        )

    def _collect_lanes_and_releases(self) -> tuple[list[Any], list[Any]]:
        lanes: list[Any] = list(self.ledger.list_lanes(active_only=False))
        releases: list[Any] = list(self.ledger.list_releases(active_only=False))
        if self._fleet_snapshots_fn is not None:
            try:
                snapshots = list(self._fleet_snapshots_fn() or ())
            except Exception:
                snapshots = []
            for snap in snapshots:
                if getattr(snap, "ok", True) is False:
                    continue
                lanes.extend(getattr(snap, "lanes", ()) or ())
                releases.extend(getattr(snap, "releases", ()) or ())
        return lanes, releases

    def _sync_factory_catalog(
        self,
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
        lanes: Sequence[Any],
        now: float,
        errors: list[str],
    ) -> dict[str, Any] | None:
        if self._catalog_unsupported or cfg.catalog_sync_interval_s <= 0:
            return None
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        lane_by_issue: dict[str, Any] = {}
        for lane in lanes:
            lid = str(getattr(lane, "lane_id", "") or "").strip()
            repo_name = str(getattr(lane, "repo_name", "") or "").strip()
            l_status = str(getattr(lane, "status", "") or "").strip()
            issue_id = str(getattr(lane, "issue_id", "") or "").strip()
            if issue_id and (issue_id not in lane_by_issue or l_status not in _TERMINAL_LANE_STATUSES):
                lane_by_issue[issue_id] = lane
            if not lid or not repo_name or l_status in ("CLEANED", "CANCELLED"):
                continue
            delivery: dict[str, Any] | None = None
            if not getattr(lane, "machine", ""):
                delivery, _, _ = _read_worktree_artifacts(getattr(lane, "worktree_path", None))
            pr_url, commit_sha = _extract_delivery_meta(delivery, lane=lane)
            item: dict[str, Any] = {
                "kind": "lane",
                "external_id": lid,
                "repo": repo_name,
                "title": str(getattr(lane, "title", "") or issue_id or lid)[:500],
                "status": l_status,
                "stage": str(getattr(lane, "stage", "") or "").strip() or None,
                "bead_id": issue_id or None,
                "lane_id": lid,
                "pr_url": pr_url,
                "commit_sha": commit_sha,
                "machine": str(getattr(lane, "machine", "") or "").strip() or None,
                "updated_at": float(getattr(lane, "updated_at", 0.0) or 0.0) or None,
            }
            by_key[("lane", lid)] = item

        bead_issues: list[Any] = []
        if repos:
            if self._uses_default_list_open_beads:
                try:
                    collected = collect_local_beads(repos, use_cache=True)
                    bead_issues = list(collected.get("issues") or [])
                except Exception:
                    bead_issues = []
            else:
                for repo_path in repos:
                    try:
                        issues, err = self._list_open_beads(repo_path)
                    except Exception:
                        continue
                    if not err and issues:
                        for iss in issues:
                            if not getattr(iss, "repo", ""):
                                try:
                                    setattr(iss, "repo", repo_path.name)
                                except Exception:
                                    pass
                            bead_issues.append(iss)

        for iss in bead_issues:
            bid = str(getattr(iss, "id", "") or "").strip()
            repo_name = str(getattr(iss, "repo", "") or "").strip()
            if not bid or not repo_name:
                continue
            matched_lane = lane_by_issue.get(bid)
            by_key[("bead", bid)] = {
                "kind": "bead",
                "external_id": bid,
                "repo": repo_name,
                "title": str(getattr(iss, "title", "") or bid)[:500],
                "status": str(getattr(iss, "status", "") or "open").strip(),
                "stage": str(getattr(matched_lane, "stage", "") or "").strip() or None if matched_lane else None,
                "bead_id": bid,
                "lane_id": str(getattr(matched_lane, "lane_id", "") or "").strip() or None if matched_lane else None,
                "machine": str(getattr(matched_lane, "machine", "") or "").strip() or None if matched_lane else None,
                "updated_at": getattr(iss, "updated_at", None) or getattr(iss, "created_at", None),
            }

        items = [by_key[k] for k in sorted(by_key.keys())][:1000]
        if not items and not self._last_catalog_hash:
            return None
        digest = hashlib.sha256(
            json.dumps(items, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()[:16]
        if (
            digest == self._last_catalog_hash
            and self._last_catalog_pushed_at > 0
            and (now - self._last_catalog_pushed_at) < cfg.catalog_sync_interval_s
        ):
            return None

        try:
            resp = client.sync_catalog(
                worker_id=worker_id,
                items=items,
                observed_at=now,
                replace=True,
                scope="all",
            )
        except ThinkerApiError as exc:
            if _is_endpoint_unsupported(exc):
                self._catalog_unsupported = True
                return None
            errors.append(f"catalog_sync_error:{exc}")
            return None

        self._last_catalog_hash = digest
        self._last_catalog_pushed_at = now
        return {
            "stored_count": int(resp.get("stored_count") or len(items)),
            "beads_count": int(resp.get("beads_count") or sum(1 for i in items if i["kind"] == "bead")),
            "lanes_count": int(resp.get("lanes_count") or sum(1 for i in items if i["kind"] == "lane")),
        }

    def _reconcile_sync_requests(
        self,
        sync_requested_actions: Sequence[Mapping[str, Any]],
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
        now: float,
        errors: list[str],
    ) -> tuple[set[str], dict[str, float], list[dict[str, Any]]]:
        """Reconcile user-initiated sync_requested_actions from Thinker (`dotfiles-dtc`).

        Returns `(force_sync_action_ids, sync_requested_ts_by_action, acked_records)`.
        """
        force_sync_ids: set[str] = set()
        sync_req_ts: dict[str, float] = {}
        reconciled: list[dict[str, Any]] = []
        if self.ledger is None or getattr(self.ledger, "read_only", False):
            return force_sync_ids, sync_req_ts, reconciled

        for action in sync_requested_actions:
            if not isinstance(action, Mapping):
                continue
            action_id = str(action.get("id") or "").strip()
            if not action_id:
                continue
            thought_id = str(action.get("thought_id") or "").strip()
            repo_name = str(action.get("repo") or "").strip()
            bead_id = str(action.get("bead_id") or "").strip()
            lane_id = str(action.get("lane_id") or "").strip()
            exec_mode = str(action.get("execution_mode") or "auto_factory").strip()
            manual_override = bool(action.get("manual_override", False))
            impl_status = str(action.get("impl_status") or "").strip()
            req_ts = _parse_utc_iso_ts(action.get("sync_requested_at"))
            if req_ts is not None:
                sync_req_ts[action_id] = req_ts
            item_key = f"bead_action:{action_id}"
            existing = self.ledger.get_thinker_watch_item(item_key)
            prev_sync = _read_progress_sync_meta(existing)

            # Case 1: User marked Done or Cancelled -> reconcile local bead + ack
            if impl_status in ("done", "cancelled"):
                bead_closed = False
                if bead_id and repo_name:
                    repo_path = _resolve_repo_for_analyze(repo_name, repos)
                    if repo_path is not None:
                        b_status, _ = self._bead_state_fn(repo_path, bead_id)
                        if b_status and b_status != "closed":
                            try:
                                self._close_bead(
                                    repo_path,
                                    bead_id,
                                    reason=f"Reconciled from Thinker action {action_id} ({impl_status})",
                                    push_dolt=cfg.sync_dolt,
                                )
                                bead_closed = True
                            except Exception as exc:
                                errors.append(f"sync_close_bead_error:{action_id}:{bead_id}:{exc}")
                next_sync = dict(prev_sync)
                next_sync.update(
                    {
                        "stopped": True,
                        "stop_reason": f"terminal_{impl_status}",
                        "manual_override": manual_override,
                        "last_impl_status": impl_status,
                        "last_checked_at": now,
                    }
                )
                self.ledger.upsert_thinker_watch_item(
                    item_key,
                    item_type="bead_action",
                    thought_id=thought_id or (existing.thought_id if existing else ""),
                    action_id=action_id,
                    stage="completed",
                    status="completed",
                    outcome_status=impl_status,
                    resolved_repo=repo_name or (existing.resolved_repo if existing else ""),
                    bead_id=bead_id or (existing.bead_id if existing else ""),
                    increment_attempts=False,
                    now=now,
                    meta={"progress_sync": next_sync, "linked_lane_id": lane_id},
                )
                ack_ts = max(now, (req_ts or now) + 0.001)
                try:
                    client.ack_bead_action_sync(action_id, worker_id=worker_id, observed_at=ack_ts)
                except ThinkerApiError as exc:
                    if not _is_endpoint_unsupported(exc):
                        errors.append(f"sync_ack_error:{action_id}:{exc}")
                reconciled.append(
                    {
                        "action_id": action_id,
                        "bead_id": bead_id,
                        "reconciled": impl_status,
                        "bead_closed": bead_closed,
                        "acked": True,
                    }
                )
                continue

            # Case 2: Non-terminal manual override -> persist locally + ack so Sync queued clears
            if exec_mode == "manual" or manual_override:
                next_sync = dict(prev_sync)
                next_sync.update(
                    {
                        "manual_override": True,
                        "stopped": True,
                        "stop_reason": "manual_override_active",
                        "last_checked_at": now,
                    }
                )
                if existing is not None:
                    self._persist_progress_sync(existing, next_sync)
                ack_ts = max(now, (req_ts or now) + 0.001)
                try:
                    client.ack_bead_action_sync(action_id, worker_id=worker_id, observed_at=ack_ts)
                except ThinkerApiError as exc:
                    if not _is_endpoint_unsupported(exc):
                        errors.append(f"sync_ack_error:{action_id}:{exc}")
                reconciled.append(
                    {
                        "action_id": action_id,
                        "bead_id": bead_id,
                        "reconciled": "manual_override",
                        "acked": True,
                    }
                )
                continue

            # Case 3: Active auto_factory sync request -> clear stale stop flags, adopt links, force progress sync
            next_sync = dict(prev_sync)
            next_sync.update(
                {
                    "stopped": False,
                    "manual_override": False,
                    "stop_reason": "",
                    "last_ignored_reason": "",
                }
            )
            server_synced = str(action.get("last_synced_at") or "").strip()
            if server_synced and _parse_utc_iso_ts(server_synced) is not None:
                next_sync["server_last_synced_at"] = server_synced

            adopted_bead = bead_id or (existing.bead_id if existing is not None else "")
            adopted_repo = repo_name or (existing.resolved_repo if existing is not None else "")
            if adopted_bead or lane_id or existing is not None:
                meta_patch: dict[str, Any] = {"progress_sync": next_sync}
                if lane_id:
                    meta_patch["linked_lane_id"] = lane_id
                self.ledger.upsert_thinker_watch_item(
                    item_key,
                    item_type="bead_action",
                    thought_id=thought_id or (existing.thought_id if existing else ""),
                    action_id=action_id,
                    stage=(existing.stage if existing is not None else "bead_created") or "bead_created",
                    status=(existing.status if existing is not None else "completed") or "completed",
                    resolved_repo=adopted_repo,
                    bead_id=adopted_bead,
                    increment_attempts=False,
                    now=now,
                    meta=meta_patch,
                )
            force_sync_ids.add(action_id)

        return force_sync_ids, sync_req_ts, reconciled

    def _sync_bead_action_progress(
        self,
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig | None = None,
        worker_id: str,
        now: float,
        errors: list[str],
        repos: Sequence[Path] = (),
        lanes: Sequence[Any] | None = None,
        releases: Sequence[Any] | None = None,
        force_sync_ids: set[str] | None = None,
        sync_requested_ts: Mapping[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        if self.ledger is None or getattr(self.ledger, "read_only", False):
            return []
        active_cfg = cfg or ThinkerWatchConfig()
        forced = set(force_sync_ids or ())
        req_ts_map = dict(sync_requested_ts or {})

        raw_items = list(self.ledger.list_thinker_watch_items(item_type="bead_action", limit=200))
        items: list[Any] = []
        linked_lane_by_action: dict[str, str] = {}
        for item in raw_items:
            if not item.action_id:
                continue
            try:
                item_meta = json.loads(getattr(item, "meta_json", "") or "{}")
            except (TypeError, ValueError):
                item_meta = {}
            linked_lane = str(item_meta.get("linked_lane_id") or "").strip() if isinstance(item_meta, dict) else ""
            if linked_lane:
                linked_lane_by_action[item.action_id] = linked_lane
            if item.bead_id or linked_lane:
                items.append(item)

        if lanes is None or releases is None:
            collected_lanes, collected_releases = self._collect_lanes_and_releases()
            lanes_list = list(collected_lanes if lanes is None else lanes)
            releases_list = list(collected_releases if releases is None else releases)
        else:
            lanes_list = list(lanes)
            releases_list = list(releases)

        dispatch_by_issue: dict[str, Any] = {}
        dispatch_by_action: dict[str, Any] = {}
        if hasattr(self.ledger, "list_dispatch_items"):
            try:
                for dit in self.ledger.list_dispatch_items(limit=500):
                    if dit.issue_id:
                        dispatch_by_issue.setdefault(dit.issue_id, dit)
                    if dit.action_id:
                        dispatch_by_action[dit.action_id] = dit
            except Exception:
                pass

        lanes_by_issue: dict[str, Any] = {}
        lanes_by_id: dict[str, Any] = {}
        for lane in lanes_list:
            lid = str(getattr(lane, "lane_id", "") or "").strip()
            if lid:
                lanes_by_id[lid] = lane
            issue_id = str(getattr(lane, "issue_id", "") or "").strip()
            if not issue_id:
                continue
            prev = lanes_by_issue.get(issue_id)
            is_active = str(getattr(lane, "status", "") or "").strip() not in _TERMINAL_LANE_STATUSES
            prev_active = (
                str(getattr(prev, "status", "") or "").strip() not in _TERMINAL_LANE_STATUSES
                if prev is not None
                else False
            )
            if (
                prev is None
                or (is_active and not prev_active)
                or (
                    is_active == prev_active
                    and float(getattr(lane, "updated_at", 0.0) or 0.0)
                    >= float(getattr(prev, "updated_at", 0.0) or 0.0)
                )
            ):
                lanes_by_issue[issue_id] = lane

        releases_by_issue: dict[str, Any] = {}
        releases_by_lane: dict[str, Any] = {}
        for rel in releases_list:
            rel_updated = float(getattr(rel, "updated_at", 0.0) or 0.0)
            issue_id = str(getattr(rel, "issue_id", "") or "").strip()
            if issue_id:
                prev_r = releases_by_issue.get(issue_id)
                if prev_r is None or rel_updated >= float(getattr(prev_r, "updated_at", 0.0) or 0.0):
                    releases_by_issue[issue_id] = rel
            lane_id = str(getattr(rel, "lane_id", "") or "").strip()
            if lane_id:
                prev_rl = releases_by_lane.get(lane_id)
                if prev_rl is None or rel_updated >= float(getattr(prev_rl, "updated_at", 0.0) or 0.0):
                    releases_by_lane[lane_id] = rel

        synced: list[dict[str, Any]] = []
        handled_forced: set[str] = set()
        heartbeat_s = float(active_cfg.progress_heartbeat_s)

        for item in items:
            is_forced = item.action_id in forced
            prev_sync = _read_progress_sync_meta(item)
            if not is_forced and (prev_sync.get("stopped") or prev_sync.get("manual_override")):
                continue

            linked_lane_id = linked_lane_by_action.get(item.action_id, "")
            lane = lanes_by_issue.get(item.bead_id) if item.bead_id else None
            if lane is None and linked_lane_id:
                lane = lanes_by_id.get(linked_lane_id)
            rel_by_issue = releases_by_issue.get(item.bead_id) if item.bead_id else None
            rel_by_lane = (
                releases_by_lane.get(lane.lane_id)
                if lane is not None
                else (releases_by_lane.get(linked_lane_id) if linked_lane_id else None)
            )
            if rel_by_issue is not None and rel_by_lane is not None:
                release = (
                    rel_by_issue
                    if float(getattr(rel_by_issue, "updated_at", 0.0) or 0.0)
                    >= float(getattr(rel_by_lane, "updated_at", 0.0) or 0.0)
                    else rel_by_lane
                )
            else:
                release = rel_by_issue if rel_by_issue is not None else rel_by_lane

            last_pushed_raw = prev_sync.get("last_pushed_at")
            last_sync_ts: float | None = (
                float(last_pushed_raw)
                if isinstance(last_pushed_raw, (int, float)) and not isinstance(last_pushed_raw, bool)
                else _parse_utc_iso_ts(prev_sync.get("server_last_synced_at"))
            )
            heartbeat_due = heartbeat_s > 0 and (last_sync_ts is None or (now - last_sync_ts) >= heartbeat_s)

            mapped: dict[str, Any] | None = None
            dispatch_item = dispatch_by_action.get(item.action_id) or (
                dispatch_by_issue.get(item.bead_id) if item.bead_id else None
            )
            if dispatch_item is not None and dispatch_item.status in (
                "paused_human_decision",
                "paused_manual_deploy",
                "retry_backoff",
                "dead_letter",
            ):
                d_status_map = {
                    "paused_human_decision": "blocked",
                    "paused_manual_deploy": "deploying",
                    "retry_backoff": "blocked",
                    "dead_letter": "failed",
                }
                d_reason = (
                    dispatch_item.pause_reason
                    or dispatch_item.dead_letter_reason
                    or dispatch_item.last_error
                    or dispatch_item.status
                )
                mapped = {
                    "impl_status": d_status_map[dispatch_item.status],
                    "lane_id": dispatch_item.lane_id or (lane.lane_id if lane is not None else None),
                    "pr_url": None,
                    "commit_sha": None,
                    "blocker_reason": d_reason,
                    "notes": f"dispatcher:{dispatch_item.status} ({d_reason[:220]})",
                    "detail": {
                        "dispatcher": {
                            "item_key": dispatch_item.item_key,
                            "pipeline_id": dispatch_item.pipeline_id,
                            "stage_name": dispatch_item.stage_name,
                            "status": dispatch_item.status,
                            "attempts": dispatch_item.attempts,
                            "base_ref": dispatch_item.base_ref,
                            "base_sha": dispatch_item.base_sha,
                        }
                    },
                }
            elif lane is None and release is None:
                # No Factory lane/release yet (or bead closed without a lane).
                prev_status = str(prev_sync.get("last_impl_status") or "").strip()
                if not is_forced and prev_status in TERMINAL_BEAD_IMPL_STATUSES:
                    continue
                if not item.bead_id or not item.resolved_repo:
                    continue
                last_bead_check = prev_sync.get("last_bead_check_at")
                check_interval = min(300.0, heartbeat_s) if heartbeat_s > 0 else 300.0
                check_due = (
                    is_forced
                    or heartbeat_due
                    or not isinstance(last_bead_check, (int, float))
                    or (now - float(last_bead_check)) >= check_interval
                )
                if not check_due:
                    continue
                repo_path = _resolve_repo_for_analyze(item.resolved_repo, repos)
                if repo_path is None:
                    continue
                bead_status, close_reason = self._bead_state_fn(repo_path, item.bead_id)
                if bead_status is None:
                    continue
                if bead_status == "closed":
                    closed_impl = _classify_closed_bead_status(close_reason)
                    note_txt = f"bead:closed ({close_reason[:300]})" if close_reason else "bead:closed"
                    mapped = {
                        "impl_status": closed_impl,
                        "lane_id": None,
                        "pr_url": None,
                        "commit_sha": None,
                        "blocker_reason": None,
                        "notes": note_txt,
                    }
                elif is_forced or heartbeat_due:
                    open_impl = "blocked" if bead_status == "blocked" else "bead_created"
                    mapped = {
                        "impl_status": open_impl,
                        "lane_id": None,
                        "pr_url": None,
                        "commit_sha": None,
                        "blocker_reason": f"Bead {item.bead_id} is blocked" if bead_status == "blocked" else None,
                        "notes": f"bead:{bead_status} (awaiting factory lane)",
                    }
                else:
                    checked_sync = dict(prev_sync)
                    checked_sync["last_bead_check_at"] = now
                    self._persist_progress_sync(item, checked_sync)
                    continue
            else:
                if lane is not None and not getattr(lane, "machine", ""):
                    delivery, blocker, intake_questions = _read_worktree_artifacts(getattr(lane, "worktree_path", None))
                else:
                    delivery, blocker, intake_questions = (None, None, None)

                mapped = _map_factory_state_to_progress(
                    lane,
                    release,
                    delivery=delivery,
                    blocker=blocker,
                    intake_questions=intake_questions,
                )
                if mapped is None:
                    continue

            fp_payload = {
                "impl_status": mapped["impl_status"],
                "bead_id": item.bead_id,
                "lane_id": mapped["lane_id"],
                "pr_url": mapped["pr_url"],
                "commit_sha": mapped["commit_sha"],
                "blocker_reason": mapped["blocker_reason"],
            }
            fingerprint = hashlib.sha256(
                json.dumps(fp_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:16]
            is_terminal = mapped["impl_status"] in TERMINAL_BEAD_IMPL_STATUSES
            if prev_sync.get("last_fingerprint") == fingerprint and not is_forced and (is_terminal or not heartbeat_due):
                continue

            had_blocker = bool(prev_sync.get("has_blocker"))
            if mapped["blocker_reason"] is not None:
                blocker_arg: Any = mapped["blocker_reason"]
                next_has_blocker = True
            elif had_blocker:
                blocker_arg = None
                next_has_blocker = False
            else:
                blocker_arg = _UNSET
                next_has_blocker = False

            obs_ts = _next_monotonic_observed_at(now, prev_sync, min_ts=req_ts_map.get(item.action_id))
            try:
                detail_arg = mapped.get("detail") if isinstance(mapped.get("detail"), Mapping) else None
                resp = client.report_bead_action_progress(
                    item.action_id,
                    worker_id=worker_id,
                    impl_status=mapped["impl_status"],
                    observed_at=obs_ts,
                    bead_id=item.bead_id if item.bead_id else _UNSET,
                    lane_id=mapped["lane_id"] if mapped["lane_id"] is not None else _UNSET,
                    pr_url=mapped["pr_url"] if mapped["pr_url"] is not None else _UNSET,
                    commit_sha=mapped["commit_sha"] if mapped["commit_sha"] is not None else _UNSET,
                    blocker_reason=blocker_arg,
                    notes=mapped["notes"] if mapped["notes"] is not None else _UNSET,
                    detail=detail_arg,
                )
            except ThinkerApiError as exc:
                if _is_progress_endpoint_unsupported(exc):
                    break
                if exc.status_code == 404 and "bead action not found" in str(exc.body or "").lower():
                    stopped_sync = dict(prev_sync)
                    stopped_sync.update({"stopped": True, "stop_reason": "action_not_found"})
                    self._persist_progress_sync(item, stopped_sync)
                    handled_forced.add(item.action_id)
                    continue
                errors.append(f"progress_sync_error:{item.action_id}:{exc}")
                continue

            handled_forced.add(item.action_id)

            if _is_manual_override_response(resp):
                stopped_sync = dict(prev_sync)
                stopped_sync.update(
                    {
                        "manual_override": True,
                        "stopped": True,
                        "stop_reason": "manual_override_active",
                        "last_ignored_reason": "manual_override_active",
                        "last_checked_at": now,
                    }
                )
                self._persist_progress_sync(item, stopped_sync)
                synced.append(
                    {
                        "action_id": item.action_id,
                        "bead_id": item.bead_id,
                        "applied": False,
                        "ignored_reason": "manual_override_active",
                    }
                )
                continue

            server_synced = _extract_action_last_synced_at(resp) or prev_sync.get("server_last_synced_at")
            ignored_reason = str(resp.get("ignored_reason") or "").strip()
            if ignored_reason == "stale_sync":
                stale_sync = dict(prev_sync)
                stale_sync.update(
                    {
                        "last_pushed_at": obs_ts,
                        "last_ignored_reason": "stale_sync",
                    }
                )
                if server_synced:
                    stale_sync["server_last_synced_at"] = str(server_synced)
                self._persist_progress_sync(item, stale_sync)
                synced.append(
                    {
                        "action_id": item.action_id,
                        "bead_id": item.bead_id,
                        "applied": False,
                        "ignored_reason": "stale_sync",
                        "observed_at": _format_utc_iso(obs_ts),
                    }
                )
                continue

            new_sync = dict(prev_sync)
            new_sync.update(
                {
                    "last_fingerprint": fingerprint,
                    "last_impl_status": mapped["impl_status"],
                    "last_pushed_at": obs_ts,
                    "last_bead_check_at": now,
                    "has_blocker": next_has_blocker,
                    "last_ignored_reason": "",
                    "manual_override": False,
                    "stopped": False,
                }
            )
            if server_synced:
                new_sync["server_last_synced_at"] = str(server_synced)
            self._persist_progress_sync(item, new_sync)
            synced.append(
                {
                    "action_id": item.action_id,
                    "bead_id": item.bead_id,
                    "applied": bool(resp.get("applied", True)),
                    "impl_status": mapped["impl_status"],
                    "observed_at": _format_utc_iso(obs_ts),
                }
            )

        # Explicitly ack any remaining sync_requested_actions that had no progress push
        for action_id in sorted(forced - handled_forced):
            ack_ts = max(now, (req_ts_map.get(action_id) or now) + 0.001)
            try:
                client.ack_bead_action_sync(action_id, worker_id=worker_id, observed_at=ack_ts)
                synced.append({"action_id": action_id, "applied": False, "acked": True})
            except ThinkerApiError as exc:
                if _is_endpoint_unsupported(exc):
                    break
                errors.append(f"sync_ack_error:{action_id}:{exc}")

        return synced

    def sync_dispatch_progress(
        self,
        *,
        action_id: str = "",
        bead_id: str = "",
        impl_status: str,
        lane_id: str | None = None,
        blocker_reason: str | None = None,
        notes: str | None = None,
        detail: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if self.ledger is None or getattr(self.ledger, "read_only", False):
            return {"applied": False, "reason": "ledger_unavailable"}
        if impl_status not in VALID_BEAD_IMPL_STATUSES:
            return {"applied": False, "reason": f"invalid_impl_status:{impl_status}"}
        cfg = load_thinker_watch_config(self.config_path)
        token = load_thinker_factory_token(env=self._env, env_path=self._env_path)
        if not token or not cfg.base_url:
            return {"applied": False, "reason": "thinker_unconfigured"}

        items = self.ledger.list_thinker_watch_items(item_type="bead_action", limit=200)
        target_item = None
        for it in items:
            if action_id and it.action_id == action_id:
                target_item = it
                break
            if bead_id and it.bead_id == bead_id and it.action_id:
                target_item = it
        if target_item is None or not target_item.action_id:
            return {"applied": False, "reason": "bead_action_not_tracked"}

        prev_sync = _read_progress_sync_meta(target_item)
        if prev_sync.get("stopped") or prev_sync.get("manual_override"):
            return {
                "applied": False,
                "action_id": target_item.action_id,
                "ignored_reason": str(prev_sync.get("stop_reason") or "stopped"),
            }

        ref_now = self.now_fn() if now is None else float(now)
        obs_ts = _next_monotonic_observed_at(ref_now, prev_sync)
        worker_id = cfg.resolved_worker_id()
        client = self._explicit_api_client or ThinkerApiClient(cfg.base_url, token)
        blocker_arg: Any = blocker_reason if blocker_reason is not None else (None if prev_sync.get("has_blocker") else _UNSET)
        try:
            resp = client.report_bead_action_progress(
                target_item.action_id,
                worker_id=worker_id,
                impl_status=impl_status,
                observed_at=obs_ts,
                bead_id=target_item.bead_id if target_item.bead_id else _UNSET,
                lane_id=lane_id if lane_id is not None else _UNSET,
                blocker_reason=blocker_arg,
                notes=notes if notes is not None else _UNSET,
                detail=detail,
            )
        except ThinkerApiError as exc:
            return {"applied": False, "action_id": target_item.action_id, "error": str(exc)}

        if _is_manual_override_response(resp):
            stopped_sync = dict(prev_sync)
            stopped_sync.update(
                {
                    "manual_override": True,
                    "stopped": True,
                    "stop_reason": "manual_override_active",
                    "last_ignored_reason": "manual_override_active",
                    "last_checked_at": ref_now,
                }
            )
            self._persist_progress_sync(target_item, stopped_sync)
            return {
                "applied": False,
                "action_id": target_item.action_id,
                "ignored_reason": "manual_override_active",
            }

        server_synced = _extract_action_last_synced_at(resp) or prev_sync.get("server_last_synced_at")
        new_sync = dict(prev_sync)
        new_sync.update(
            {
                "last_impl_status": impl_status,
                "last_pushed_at": obs_ts,
                "has_blocker": blocker_reason is not None,
                "last_ignored_reason": "",
                "manual_override": False,
            }
        )
        if server_synced:
            new_sync["server_last_synced_at"] = str(server_synced)
        self._persist_progress_sync(target_item, new_sync)
        return {
            "applied": True,
            "action_id": target_item.action_id,
            "bead_id": target_item.bead_id,
            "impl_status": impl_status,
            "observed_at": _format_utc_iso(obs_ts),
        }

    def _process_bead_action(
        self,
        action: Mapping[str, Any],
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
    ) -> dict[str, Any]:
        action_id = str(action.get("id") or "").strip()
        thought_id = str(action.get("thought_id") or "").strip()
        repo_name = str(action.get("repo") or "").strip()
        title = str(action.get("title") or "").strip()
        description = str(action.get("description") or "").strip()
        issue_type = str(action.get("issue_type") or "task").strip()
        if issue_type not in VALID_ISSUE_TYPES:
            issue_type = "task"
        priority = _clamp_int(action.get("priority"), 2, 0, 4)
        mode = str(action.get("mode") or "create_bead").strip()
        item_key = f"bead_action:{action_id}"
        now = float(self.now_fn())

        existing = self.ledger.get_thinker_watch_item(item_key)
        base_sync = _read_progress_sync_meta(existing)
        action_bead_id = str(action.get("bead_id") or "").strip()
        repo_changed = bool(existing is not None and existing.resolved_repo and repo_name and existing.resolved_repo != repo_name)
        if (
            existing is not None
            and existing.bead_id
            and existing.status in ("completed", "bead_created")
            and (not repo_changed or action_bead_id == existing.bead_id)
        ):
            resolved_repo = repo_name if repo_changed else (existing.resolved_repo or repo_name)
            complete_resp = client.complete_bead_action(
                action_id,
                worker_id=worker_id,
                success=True,
                bead_id=existing.bead_id,
                repo=resolved_repo,
            )
            next_sync, _manual_ov, sync_changed = _merge_complete_sync_meta(complete_resp, base_sync)
            meta_update: dict[str, Any] | None = {"progress_sync": next_sync} if sync_changed else None
            if repo_changed:
                note_msg = (
                    f"repo_changed:{existing.resolved_repo}->{repo_name}; "
                    f"existing bead {existing.bead_id} remains in {existing.resolved_repo}"
                )
                try:
                    client.report_bead_action_progress(
                        action_id,
                        worker_id=worker_id,
                        impl_status="bead_created",
                        observed_at=_next_monotonic_observed_at(now, next_sync),
                        bead_id=existing.bead_id,
                        notes=note_msg,
                    )
                except ThinkerApiError:
                    pass
                self.ledger.upsert_thinker_watch_item(
                    item_key,
                    item_type="bead_action",
                    thought_id=thought_id,
                    action_id=action_id,
                    stage="completed",
                    status="completed",
                    outcome_status="promoted_bead",
                    resolved_repo=resolved_repo,
                    bead_id=existing.bead_id,
                    increment_attempts=False,
                    now=now,
                    meta=meta_update,
                )
            elif existing.status != "completed":
                self.ledger.mark_thinker_watch_completed(
                    item_key,
                    stage="completed",
                    outcome_status="promoted_bead",
                    resolved_repo=resolved_repo,
                    bead_id=existing.bead_id,
                    now=now,
                    meta_update=meta_update,
                )
            elif meta_update is not None:
                self._persist_progress_sync(existing, next_sync)
            return {
                "action_id": action_id,
                "ok": True,
                "bead_id": existing.bead_id,
                "repo": resolved_repo,
                "idempotent": True,
                "repo_changed": repo_changed,
            }

        repo_path, reason_code, blocker_reason = _resolve_bead_action_repo(
            repo_name,
            repos,
            home_dir=self._home_dir,
            enforce_beads_on_discovered=self._uses_default_file_bead,
        )
        if repo_path is None:
            err = blocker_reason or f"unknown_or_unavailable_repo:{repo_name}"
            code = reason_code or "repo_not_cloned"
            manual_override = False
            sync_meta = dict(base_sync)
            try:
                complete_resp = client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
                sync_meta, manual_override, _sync_changed = _merge_complete_sync_meta(complete_resp, sync_meta)
            except ThinkerApiError:
                pass
            if not manual_override:
                obs_ts = _next_monotonic_observed_at(now, sync_meta)
                try:
                    prog_resp = client.report_bead_action_progress(
                        action_id,
                        worker_id=worker_id,
                        impl_status="failed",
                        observed_at=obs_ts,
                        blocker_reason=err,
                        detail={"reason_code": code, "repo": repo_name},
                    )
                    sync_meta, manual_override, _prog_changed = _merge_complete_sync_meta(prog_resp, sync_meta)
                    if not manual_override:
                        ignored_reason = str(prog_resp.get("ignored_reason") or "").strip()
                        if ignored_reason == "stale_sync":
                            sync_meta.update(
                                {
                                    "last_pushed_at": obs_ts,
                                    "last_ignored_reason": "stale_sync",
                                }
                            )
                        else:
                            sync_meta.update(
                                {
                                    "last_impl_status": "failed",
                                    "has_blocker": True,
                                    "last_pushed_at": obs_ts,
                                    "last_ignored_reason": "",
                                }
                            )
                except ThinkerApiError:
                    pass
            item_meta: dict[str, Any] = {
                "reason_code": code,
                "blocker_reason": err,
                "detail": {"reason_code": code, "repo": repo_name},
            }
            if sync_meta:
                item_meta["progress_sync"] = sync_meta
            alert_id = ""
            if not manual_override and code in ("repo_not_cloned", "repo_missing_beads"):
                parsed_repo = parse_repo_owner_and_name(repo_name)
                if parsed_repo is not None:
                    alert_owner, alert_name = parsed_repo
                    base_home = Path(self._home_dir).expanduser() if self._home_dir is not None else Path.home()
                    target_repo_dir = str(base_home / "code" / alert_name)
                    alert_payload = build_repo_init_blocked_alert(
                        owner=alert_owner,
                        name=alert_name,
                        reason_code=code,
                        error=err,
                        repo_dir=target_repo_dir,
                        action_id=action_id,
                        thought_id=thought_id,
                        handoff_title=title,
                    )
                    try:
                        alert, _created = self.ledger.open_alert(
                            alert_payload["title"],
                            body=alert_payload["body"],
                            source=REPO_INIT_ALERT_SOURCE,
                            sound=alert_payload["sound"],
                            repo=alert_name,
                            repo_path=target_repo_dir,
                            dedupe_key=alert_payload["dedupe_key"],
                            now=now,
                        )
                        alert_id = alert.alert_id
                        item_meta["alert_id"] = alert_id
                    except Exception:
                        pass
            self.ledger.upsert_thinker_watch_item(
                item_key,
                item_type="bead_action",
                thought_id=thought_id,
                action_id=action_id,
                stage="bead_action",
                status="failed",
                resolved_repo=repo_name,
                last_error=err,
                increment_attempts=True,
                now=now,
                meta=item_meta,
            )
            failed_result: dict[str, Any] = {
                "action_id": action_id,
                "ok": False,
                "error": err,
                "reason_code": code,
                "blocker_reason": err,
                "repo": repo_name,
                "manual_override": manual_override,
            }
            if alert_id:
                failed_result["alert_id"] = alert_id
            return failed_result

        parsed_ready_repo = parse_repo_owner_and_name(repo_name)
        if parsed_ready_repo is not None:
            ready_owner, ready_name = parsed_ready_repo
            try:
                self.ledger.resolve_alerts(
                    dedupe_key=repo_init_dedupe_key(ready_owner, ready_name),
                    source=REPO_INIT_ALERT_SOURCE,
                    resolved_by="thinker_repo_ready",
                    now=now,
                )
            except Exception:
                pass

        labels: tuple[str, ...] = ("thinker", cfg.auto_spawn_label) if mode == "auto_factory" else ("thinker",)
        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="bead_action",
            thought_id=thought_id,
            action_id=action_id,
            stage="bead_action",
            status="in_progress",
            resolved_repo=repo_name,
            increment_attempts=True,
            now=now,
            meta={"mode": mode, "labels": list(labels)},
        )
        try:
            res = self._file_bead(
                repo_path,
                title,
                description=description,
                priority=priority,
                issue_type=issue_type,
                labels=labels,
                push_dolt=cfg.sync_dolt,
            )
        except Exception as exc:
            err = f"file_bead_error:{type(exc).__name__}:{exc}"
            fail_meta: dict[str, Any] | None = None
            try:
                complete_resp = client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
                fail_sync, _manual_ov, sync_changed = _merge_complete_sync_meta(complete_resp, base_sync)
                if sync_changed:
                    fail_meta = {"progress_sync": fail_sync}
            except ThinkerApiError:
                pass
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="bead_action",
                increment_attempts=False,
                now=now,
                meta_update=fail_meta,
            )
            return {"action_id": action_id, "ok": False, "error": err}

        bead_id = str(res.get("issue_id") or res.get("bead_id") or res.get("id") or "").strip()
        if not bead_id or res.get("ok") is False:
            err = str(res.get("error") or "file_bead_missing_id")
            fail_meta = None
            try:
                complete_resp = client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
                fail_sync, _manual_ov, sync_changed = _merge_complete_sync_meta(complete_resp, base_sync)
                if sync_changed:
                    fail_meta = {"progress_sync": fail_sync}
            except ThinkerApiError:
                pass
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="bead_action",
                increment_attempts=False,
                now=now,
                meta_update=fail_meta,
            )
            return {"action_id": action_id, "ok": False, "error": err}

        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="bead_action",
            thought_id=thought_id,
            action_id=action_id,
            stage="bead_created",
            status="bead_created",
            resolved_repo=repo_path.name,
            bead_id=bead_id,
            increment_attempts=False,
            now=now,
            meta={"mode": mode, "labels": list(labels)},
        )
        complete_resp = client.complete_bead_action(
            action_id,
            worker_id=worker_id,
            success=True,
            bead_id=bead_id,
            repo=repo_path.name,
        )
        complete_meta: dict[str, Any] = {"mode": mode, "labels": list(labels)}
        done_sync, _manual_ov, sync_changed = _merge_complete_sync_meta(complete_resp, base_sync)
        if sync_changed:
            complete_meta["progress_sync"] = done_sync
        self.ledger.mark_thinker_watch_completed(
            item_key,
            stage="completed",
            outcome_status="promoted_bead",
            resolved_repo=repo_path.name,
            bead_id=bead_id,
            now=now,
            meta_update=complete_meta,
        )
        return {
            "action_id": action_id,
            "ok": True,
            "bead_id": bead_id,
            "repo": repo_path.name,
            "labels": list(labels),
        }

    def status(
        self,
        *,
        cfg_override: ThinkerWatchConfig | None = None,
        check_remote: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        cfg = cfg_override or load_thinker_watch_config(self.config_path, env=self._env)
        token_configured = bool(
            self._explicit_api_client is not None
            or load_thinker_factory_token(env=self._env, env_path=self._env_path)
        )
        items = [item.to_dict() for item in self.ledger.list_thinker_watch_items(limit=limit)]
        out: dict[str, Any] = {
            "config": cfg.to_dict(),
            "token_configured": token_configured,
            "tracked_items": items,
        }
        if check_remote:
            client = self._get_api_client(cfg)
            if client is None:
                out["remote_status"] = None
                out["remote_error"] = "missing_token"
            else:
                try:
                    out["remote_status"] = client.get_status()
                except ThinkerApiError as exc:
                    out["remote_status"] = None
                    out["remote_error"] = str(exc)
        return out

    def tick(
        self,
        *,
        cfg_override: ThinkerWatchConfig | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        cfg = cfg_override or load_thinker_watch_config(self.config_path, env=self._env)
        now = float(self.now_fn())
        env_paused = _parse_bool_env((os.environ if self._env is None else self._env).get(ENV_PAUSED))
        effective_paused = env_paused if env_paused is not None else cfg.paused

        if not force:
            if not cfg.enabled:
                return {"ok": True, "skipped": True, "reason": "disabled", "ts": now}
            if effective_paused:
                reason = "env_paused" if env_paused is True else "paused"
                return {"ok": True, "skipped": True, "reason": reason, "ts": now}
            if self._last_poll_at > 0 and (now - self._last_poll_at) < cfg.poll_interval_s:
                return {"ok": True, "skipped": True, "reason": "poll_cooldown", "ts": now}

        client = self._get_api_client(cfg)
        if client is None:
            return {"ok": True, "skipped": True, "reason": "missing_token", "ts": now}

        self._last_poll_at = now
        if dry_run:
            try:
                remote_status = client.get_status()
                return {
                    "ok": True,
                    "skipped": False,
                    "dry_run": True,
                    "ts": now,
                    "remote_status": remote_status,
                }
            except ThinkerApiError as exc:
                return {
                    "ok": False,
                    "skipped": False,
                    "dry_run": True,
                    "ts": now,
                    "error": str(exc),
                }

        worker_id = cfg.resolved_worker_id()
        effective_lease_seconds = min(
            3600,
            max(
                30,
                max(
                    int(cfg.lease_seconds),
                    int(cfg.max_analyze * cfg.stage2_timeout_s) + 180
                    if cfg.max_analyze > 0 and cfg.stage2_timeout_s > 0
                    else 0,
                ),
            ),
        )
        try:
            batch = client.claim(
                worker_id=worker_id,
                max_organize=cfg.max_organize,
                max_analyze=cfg.max_analyze,
                max_bead_actions=cfg.max_bead_actions,
                lease_seconds=effective_lease_seconds,
            )
        except ThinkerApiError as exc:
            return {"ok": False, "skipped": False, "dry_run": False, "ts": now, "error": str(exc)}

        organize_batch = list(batch.get("organize_batch") or [])
        analyze_batch = list(batch.get("analyze_batch") or [])
        bead_actions = list(batch.get("bead_actions") or [])
        sync_requested_actions = list(batch.get("sync_requested_actions") or [])
        has_tracked_actions = bool(
            self.ledger is not None
            and not getattr(self.ledger, "read_only", False)
            and self.ledger.list_thinker_watch_items(item_type="bead_action", limit=1)
        )
        need_repos = bool(
            organize_batch
            or analyze_batch
            or bead_actions
            or sync_requested_actions
            or has_tracked_actions
            or (cfg.catalog_sync_interval_s > 0 and not self._catalog_unsupported)
        )
        repos = self._safe_discover_repos() if need_repos else []
        wiki_dir = self._resolve_wiki_dir(cfg) if (organize_batch or analyze_batch) else None

        organized: list[dict[str, Any]] = []
        analyzed: list[dict[str, Any]] = []
        beads_executed: list[dict[str, Any]] = []
        errors: list[str] = []

        with contextlib.ExitStack() as wiki_stack:
            effective_wiki_dir = wiki_dir
            wiki_freshness_note = ""
            wiki_freshness_meta: dict[str, Any] | None = None
            if (organize_batch or analyze_batch) and wiki_dir is not None:
                effective_wiki_dir, wiki_res = wiki_stack.enter_context(
                    ephemeral_origin_worktree(wiki_dir, prefix="factory-thinker-wiki-")
                )
                if wiki_res is not None:
                    wiki_freshness_meta = {
                        "source": wiki_res.source,
                        "base_ref": wiki_res.base_ref,
                        "base_sha": wiki_res.base_sha,
                        "fetch_ok": wiki_res.fetch_ok,
                        "fallback_used": wiki_res.fallback_used,
                        "primary_behind_count": wiki_res.primary_behind_count,
                        "primary_dirty": wiki_res.primary_dirty,
                    }
                    if (wiki_res.fetch_attempted and wiki_res.fetch_ok is False) or wiki_res.source == "primary_fallback":
                        wiki_freshness_note = self._record_freshness_fallback(
                            scope="wiki",
                            path=wiki_dir,
                            resolution=wiki_res,
                        )

            for thought in organize_batch:
                if not isinstance(thought, Mapping) or not str(thought.get("id") or "").strip():
                    continue
                try:
                    res = self._process_organize_item(
                        thought,
                        client=client,
                        cfg=cfg,
                        worker_id=worker_id,
                        repos=repos,
                        wiki_dir=effective_wiki_dir,
                    )
                    organized.append(res)
                    if not res.get("ok"):
                        errors.append(str(res.get("error") or "stage1_failed"))
                except Exception as exc:
                    errors.append(f"organize_error:{type(exc).__name__}:{exc}")

            for bundle in analyze_batch:
                if not isinstance(bundle, Mapping):
                    continue
                thought = bundle.get("thought")
                if not isinstance(thought, Mapping) or not str(thought.get("id") or "").strip():
                    continue
                try:
                    res = self._process_analyze_item(
                        bundle,
                        client=client,
                        cfg=cfg,
                        worker_id=worker_id,
                        repos=repos,
                        wiki_dir=effective_wiki_dir,
                        wiki_freshness_note=wiki_freshness_note,
                        wiki_freshness_meta=wiki_freshness_meta,
                    )
                    analyzed.append(res)
                    if not res.get("ok"):
                        errors.append(str(res.get("error") or "stage2_failed"))
                except Exception as exc:
                    errors.append(f"analyze_error:{type(exc).__name__}:{exc}")

        dispatched_action_ids: set[str] = set()
        for action in bead_actions:
            if not isinstance(action, Mapping) or not str(action.get("id") or "").strip():
                continue
            dispatched_action_ids.add(str(action.get("id") or "").strip())
            try:
                res = self._process_bead_action(
                    action,
                    client=client,
                    cfg=cfg,
                    worker_id=worker_id,
                    repos=repos,
                )
                beads_executed.append(res)
                if not res.get("ok"):
                    errors.append(str(res.get("error") or "bead_action_failed"))
            except Exception as exc:
                errors.append(f"bead_action_error:{type(exc).__name__}:{exc}")

        lanes_all, releases_all = self._collect_lanes_and_releases()
        catalog_synced = self._sync_factory_catalog(
            client=client,
            cfg=cfg,
            worker_id=worker_id,
            repos=repos,
            lanes=lanes_all,
            now=now,
            errors=errors,
        )

        force_sync_ids, sync_req_ts, sync_reconciled = self._reconcile_sync_requests(
            sync_requested_actions,
            client=client,
            cfg=cfg,
            worker_id=worker_id,
            repos=repos,
            now=now,
            errors=errors,
        )
        # Actions just dispatched via /complete already cleared sync_requested_at on server
        force_sync_ids -= dispatched_action_ids

        progress_synced = self._sync_bead_action_progress(
            client=client,
            cfg=cfg,
            worker_id=worker_id,
            now=now,
            errors=errors,
            repos=repos,
            lanes=lanes_all,
            releases=releases_all,
            force_sync_ids=force_sync_ids,
            sync_requested_ts=sync_req_ts,
        )

        return {
            "ok": len(errors) == 0,
            "skipped": False,
            "dry_run": False,
            "ts": now,
            "worker_id": worker_id,
            "organized": organized,
            "analyzed": analyzed,
            "bead_actions": beads_executed,
            "progress_synced": progress_synced,
            "sync_reconciled": sync_reconciled,
            "catalog_synced": catalog_synced,
            "errors": errors,
        }


def tick_thinker_watch(
    ledger: FactoryLedger,
    *,
    config_path: str | Path | None = None,
    cfg_override: ThinkerWatchConfig | None = None,
    force: bool = False,
    dry_run: bool = False,
    api_client: ThinkerApiClient | None = None,
    flash_router: FlashRouter | None = None,
    jev_router: FactoryJevRouter | None = None,
    agy_runner: Callable[..., tuple[int, str, str]] | None = None,
    list_open_beads_fn: Callable[..., tuple[list[Any], str | None]] | None = None,
    discover_repos_fn: Callable[[], list[Path]] | None = None,
    file_bead_fn: Callable[..., dict[str, Any]] | None = None,
    wiki_dir: str | Path | None = None,
    fleet_snapshots_fn: Callable[[], Sequence[Any]] | None = None,
    home_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    watcher = ThinkerWatcher(
        ledger,
        config_path=config_path,
        api_client=api_client,
        flash_router=flash_router,
        jev_router=jev_router,
        agy_runner=agy_runner,
        list_open_beads_fn=list_open_beads_fn,
        discover_repos_fn=discover_repos_fn,
        file_bead_fn=file_bead_fn,
        wiki_dir=wiki_dir,
        fleet_snapshots_fn=fleet_snapshots_fn,
        home_dir=home_dir,
        env=env,
        env_path=env_path,
        now_fn=now_fn,
    )
    return watcher.tick(cfg_override=cfg_override, force=force, dry_run=dry_run)
