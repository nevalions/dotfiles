"""Managed Wiki Hub, delta receipt validation, and serialized Master HQ writer queue."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import zlib

from .ledger import FactoryLedger, WikiQueueRecord

SCHEMA_VERSION = 1
DEFAULT_WIKI_DIR = Path.home() / "vault" / "linroot-wiki-code"
DEFAULT_WIKI_REMOTE_URL = "ssh://git@git.butakov.su:2222/nevalions/linroot-wiki-code.git"
DEFAULT_WIKI_REMOTE = "origin"
DEFAULT_WIKI_BRANCH = "main"
VALID_WIKI_MODES = frozenset({"queue", "direct"})
VALID_WIKI_KINDS = frozenset({"ingest", "bump", "review-fix"})
DEFAULT_WIKI_KIND = "ingest"
INDEX_SUMMARY_MAX_LEN = 180
VALID_TOPIC_CATEGORIES = frozenset({"topics", "entities", "synthesis"})
CATEGORY_TO_TYPE = {
    "topics": "topic",
    "entities": "entity",
    "synthesis": "synthesis",
}
CATEGORY_TO_HEADING = {
    "sources": "Sources",
    "topics": "Topics",
    "entities": "Entities",
    "synthesis": "Synthesis",
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,119}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
LOG_ENTRY_HEADING_RE = re.compile(r"^## \[(\d{4}-\d{2})-\d{2}\b")
LOG_ARCHIVE_LINK_RE = re.compile(r"^\s*[-*]\s+\[\[RW/logs/(\d{4}-\d{2})(?:\.md)?\]\]")
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"Authorization:\s*Bearer\s+[A-Za-z0-9._-]{12,}", re.IGNORECASE),
)
WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
REF_LINK_DEF_RE = re.compile(r" {0,3}\[[^\]]+\]:[ \t]+\S[^\r\n]*")
AUTOLINK_RE = re.compile(
    r"<(?:https?|mailto):[^\s<>]+>"
    r"|<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+>",
    re.IGNORECASE,
)
BARE_URL_RE = re.compile(r"https?://(?:<[A-Za-z][A-Za-z0-9_.-]*>|[^\s`<>\"'])+")
BARE_PLACEHOLDER_RE = re.compile(r"(?:<[A-Za-z][A-Za-z0-9_.-]*>)+")
_URL_TRAILING_PUNCT = frozenset(".,;:!?'\"")
_URL_CLOSING_DELIMS = {")": "(", "]": "[", "}": "{"}
DEFAULT_MARKDOWNLINT_CONFIG_JSON = (
    json.dumps(
        {
            "ignores": ["RW/raw-evidence/**"],
            "config": {
                "MD013": False,
                "MD060": False,
                "MD025": False,
            },
        },
        indent=2,
    )
    + "\n"
)
MARKDOWNLINT_DIAG_RE = re.compile(r"^(.+?):(\d+)(?::\d+)?\s+(.+)$")
MARKDOWNLINT_BANNER_RE = re.compile(r"^(?:markdownlint-cli2\s+v|Finding:|Linting:|Summary:)")
WIKI_HUB_LINT_DEDUPE_KEY = "wiki_hub:preexisting_markdownlint"


class WikiValidationError(ValueError):
    """Non-retryable validation or schema/lint failure."""


class WikiTransientError(RuntimeError):
    """Retryable git/network/push failure."""


@dataclass(frozen=True)
class WikiHubConfig:
    wiki_dir: Path = DEFAULT_WIKI_DIR
    remote_url: str = DEFAULT_WIKI_REMOTE_URL
    remote: str = DEFAULT_WIKI_REMOTE
    branch: str = DEFAULT_WIKI_BRANCH
    mode: str = "queue"
    sync_interval_s: float = 300.0
    max_attempts: int = 5
    writer_lock_stale_s: float = 300.0
    git_network_timeout_s: float = 60.0
    retry_backoff_base_s: float = 30.0
    retry_backoff_max_s: float = 300.0
    failed_transient_cooldown_s: float = 600.0
    nff_push_retries: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "wiki_dir": str(self.wiki_dir),
            "remote_url": self.remote_url,
            "remote": self.remote,
            "branch": self.branch,
            "mode": self.mode,
            "sync_interval_s": self.sync_interval_s,
            "max_attempts": self.max_attempts,
            "writer_lock_stale_s": self.writer_lock_stale_s,
            "git_network_timeout_s": self.git_network_timeout_s,
            "retry_backoff_base_s": self.retry_backoff_base_s,
            "retry_backoff_max_s": self.retry_backoff_max_s,
            "failed_transient_cooldown_s": self.failed_transient_cooldown_s,
            "nff_push_retries": self.nff_push_retries,
        }


def default_wiki_config_path() -> Path:
    env_path = os.environ.get("FACTORY_WIKI_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base / "factory" / "wiki.json"


def _read_config_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_wiki_config(path: Path | None = None) -> WikiHubConfig:
    cfg_path = path or default_wiki_config_path()
    raw = _read_config_file(cfg_path)

    wiki_dir_raw = os.environ.get("FACTORY_WIKI_DIR", "").strip() or str(raw.get("wiki_dir") or DEFAULT_WIKI_DIR)
    remote_url = os.environ.get("FACTORY_WIKI_REMOTE_URL", "").strip() or str(
        raw.get("remote_url") or DEFAULT_WIKI_REMOTE_URL
    )
    remote = str(raw.get("remote") or DEFAULT_WIKI_REMOTE).strip() or DEFAULT_WIKI_REMOTE
    branch = str(raw.get("branch") or DEFAULT_WIKI_BRANCH).strip() or DEFAULT_WIKI_BRANCH
    mode_raw = (os.environ.get("FACTORY_WIKI_MODE", "").strip() or str(raw.get("mode") or "queue")).lower()
    mode = mode_raw if mode_raw in VALID_WIKI_MODES else "queue"

    def _pos_float(val: Any, default: float) -> float:
        try:
            f = float(val)
            return f if f > 0 else default
        except (TypeError, ValueError):
            return default

    def _pos_int(val: Any, default: int) -> int:
        try:
            i = int(val)
            return i if i > 0 else default
        except (TypeError, ValueError):
            return default

    return WikiHubConfig(
        wiki_dir=Path(wiki_dir_raw).expanduser(),
        remote_url=remote_url,
        remote=remote,
        branch=branch,
        mode=mode,
        sync_interval_s=_pos_float(raw.get("sync_interval_s"), 300.0),
        max_attempts=_pos_int(raw.get("max_attempts"), 5),
        writer_lock_stale_s=_pos_float(raw.get("writer_lock_stale_s"), 300.0),
        git_network_timeout_s=_pos_float(raw.get("git_network_timeout_s"), 60.0),
        retry_backoff_base_s=_pos_float(raw.get("retry_backoff_base_s"), 30.0),
        retry_backoff_max_s=_pos_float(raw.get("retry_backoff_max_s"), 300.0),
        failed_transient_cooldown_s=_pos_float(raw.get("failed_transient_cooldown_s"), 600.0),
        nff_push_retries=_pos_int(raw.get("nff_push_retries"), 3),
    )


def save_wiki_config(cfg: WikiHubConfig, path: Path | None = None) -> Path:
    cfg_path = path or default_wiki_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)
    return cfg_path


def resolve_wiki_dir(cfg: WikiHubConfig | None = None) -> Path:
    return (cfg or load_wiki_config()).wiki_dir


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not env.get("GIT_SSH_COMMAND"):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_s: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=_git_env(),
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd,
            124,
            stdout="",
            stderr=f"Command {cmd!r} timed out after {timeout_s} seconds",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            cmd,
            126,
            stdout="",
            stderr=f"git execution error: {exc}",
        )


def _prune_wiki_worktrees(wiki_dir: Path) -> None:
    if not wiki_dir.exists():
        return
    try:
        _run_git(["worktree", "prune"], cwd=wiki_dir, timeout_s=15.0)
    except Exception:
        pass


def find_markdownlint() -> str | None:
    found = shutil.which("markdownlint-cli2")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "markdownlint-cli2"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def inspect_wiki_hub(cfg: WikiHubConfig | None = None) -> dict[str, Any]:
    conf = cfg or load_wiki_config()
    wiki_dir = conf.wiki_dir
    exists = wiki_dir.exists()
    is_git_repo = False
    head_sha = ""
    dirty = False
    branch = conf.branch
    if exists:
        rev = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=wiki_dir, timeout_s=10.0)
        is_git_repo = rev.returncode == 0 and rev.stdout.strip() == "true"
        if is_git_repo:
            sha_proc = _run_git(["rev-parse", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
            if sha_proc.returncode == 0:
                head_sha = sha_proc.stdout.strip()
            br_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
            if br_proc.returncode == 0 and br_proc.stdout.strip():
                branch = br_proc.stdout.strip()
            st_proc = _run_git(["status", "--porcelain"], cwd=wiki_dir, timeout_s=10.0)
            if st_proc.returncode == 0:
                dirty = bool(st_proc.stdout.strip())
    ml_path = find_markdownlint()
    return {
        "exists": exists,
        "is_git_repo": is_git_repo,
        "wiki_dir": str(wiki_dir),
        "remote_url": conf.remote_url,
        "remote": conf.remote,
        "branch": branch,
        "configured_branch": conf.branch,
        "mode": conf.mode,
        "head_sha": head_sha,
        "dirty": dirty,
        "rw_index_exists": (wiki_dir / "RW" / "index.md").exists(),
        "schema_exists": (wiki_dir / "SCHEMA.md").exists(),
        "markdownlint_available": ml_path is not None,
        "markdownlint_path": ml_path,
    }


def ensure_wiki_hub_synced(
    cfg: WikiHubConfig | None = None,
    *,
    auto_clone: bool = False,
) -> dict[str, Any]:
    conf = cfg or load_wiki_config()
    wiki_dir = conf.wiki_dir
    if not wiki_dir.exists():
        if not auto_clone:
            return {
                "ok": False,
                "action": "missing",
                "wiki_dir": str(wiki_dir),
                "error": "wiki_dir does not exist",
            }
        wiki_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            clone_proc = _run_git(
                ["clone", "--branch", conf.branch, conf.remote_url, str(wiki_dir)],
                timeout_s=max(60.0, conf.git_network_timeout_s),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "action": "clone_failed",
                "wiki_dir": str(wiki_dir),
                "error": str(exc)[:400],
            }
        if clone_proc.returncode != 0:
            return {
                "ok": False,
                "action": "clone_failed",
                "wiki_dir": str(wiki_dir),
                "error": (clone_proc.stderr or clone_proc.stdout).strip()[:400],
            }
        sha_proc = _run_git(["rev-parse", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
        return {
            "ok": True,
            "action": "cloned",
            "wiki_dir": str(wiki_dir),
            "head_sha": sha_proc.stdout.strip() if sha_proc.returncode == 0 else "",
        }

    rev = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=wiki_dir, timeout_s=10.0)
    if rev.returncode != 0 or rev.stdout.strip() != "true":
        return {
            "ok": False,
            "action": "not_git_repo",
            "wiki_dir": str(wiki_dir),
            "error": f"{wiki_dir} exists but is not a git repository",
        }

    _prune_wiki_worktrees(wiki_dir)

    br_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
    current_branch = br_proc.stdout.strip() if br_proc.returncode == 0 else ""
    st_proc = _run_git(["status", "--porcelain"], cwd=wiki_dir, timeout_s=10.0)
    dirty = st_proc.returncode != 0 or bool(st_proc.stdout.strip())
    if dirty or current_branch != conf.branch:
        return {
            "ok": True,
            "action": "dirty_skipped",
            "wiki_dir": str(wiki_dir),
            "branch": current_branch,
            "dirty": dirty,
        }

    before_proc = _run_git(["rev-parse", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
    before_sha = before_proc.stdout.strip() if before_proc.returncode == 0 else ""

    try:
        fetch_proc = _run_git(
            ["fetch", conf.remote, conf.branch],
            cwd=wiki_dir,
            timeout_s=conf.git_network_timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "ok": False,
            "action": "fetch_failed",
            "wiki_dir": str(wiki_dir),
            "error": str(exc)[:400],
        }
    if fetch_proc.returncode != 0:
        return {
            "ok": False,
            "action": "fetch_failed",
            "wiki_dir": str(wiki_dir),
            "error": (fetch_proc.stderr or fetch_proc.stdout).strip()[:400],
        }

    ff_proc = _run_git(
        ["merge", "--ff-only", f"{conf.remote}/{conf.branch}"],
        cwd=wiki_dir,
        timeout_s=20.0,
    )
    if ff_proc.returncode != 0:
        return {
            "ok": False,
            "action": "ff_failed",
            "wiki_dir": str(wiki_dir),
            "error": (ff_proc.stderr or ff_proc.stdout).strip()[:400],
        }

    after_proc = _run_git(["rev-parse", "HEAD"], cwd=wiki_dir, timeout_s=10.0)
    after_sha = after_proc.stdout.strip() if after_proc.returncode == 0 else ""
    action = "up_to_date" if before_sha == after_sha else "synced"
    return {
        "ok": True,
        "action": action,
        "wiki_dir": str(wiki_dir),
        "head_sha": after_sha,
    }


def init_wiki_hub(
    cfg: WikiHubConfig | None = None,
    *,
    clone: bool = True,
    config_path: Path | None = None,
) -> dict[str, Any]:
    conf = cfg or load_wiki_config(config_path)
    saved_path = save_wiki_config(conf, config_path)
    sync_result = ensure_wiki_hub_synced(conf, auto_clone=clone)
    status = inspect_wiki_hub(conf)
    return {
        "ok": bool(sync_result.get("ok")),
        "config_path": str(saved_path),
        "sync": sync_result,
        "hub": status,
    }


def _check_no_secrets(value: Any, path: str = "payload") -> None:
    if isinstance(value, str):
        for pat in SECRET_PATTERNS:
            if pat.search(value):
                raise WikiValidationError(f"Secret-like pattern rejected in {path}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _check_no_secrets(v, f"{path}.{k}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for idx, item in enumerate(value):
            _check_no_secrets(item, f"{path}[{idx}]")


def _validate_slug(slug: Any, field_name: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug.strip()):
        raise WikiValidationError(
            f"Invalid {field_name} slug {slug!r}: must match ^[a-z0-9][a-z0-9-]{{0,119}}$"
        )
    return slug.strip()


def _clean_str_list(items: Any, field_name: str) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise WikiValidationError(f"{field_name} must be a list of strings")
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in out:
            out.append(s)
    return out


def _validate_rel_wiki_path(raw_path: str, field_name: str) -> str:
    norm = raw_path.strip().replace("\\", "/")
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        raise WikiValidationError(f"Invalid path traversal in {field_name}: {raw_path!r}")
    if not norm.startswith("RW/"):
        raise WikiValidationError(f"{field_name} must stay within RW/: {raw_path!r}")
    return norm


def _resolve_wiki_kind(kind_raw: Any) -> str:
    if kind_raw is None or (isinstance(kind_raw, str) and not kind_raw.strip()):
        return DEFAULT_WIKI_KIND
    if not isinstance(kind_raw, str):
        raise WikiValidationError(
            f"Invalid kind {kind_raw!r}: must be one of {sorted(VALID_WIKI_KINDS)}"
        )
    kind = kind_raw.strip()
    if kind not in VALID_WIKI_KINDS:
        raise WikiValidationError(
            f"Invalid kind {kind_raw!r}: must be one of {sorted(VALID_WIKI_KINDS)}"
        )
    return kind


def validate_wiki_delta(
    raw: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise WikiValidationError("Delta payload must be a JSON object")

    _check_no_secrets(raw)
    defs = dict(defaults or {})

    schema_ver = raw.get("schema_version", SCHEMA_VERSION)
    if schema_ver != SCHEMA_VERSION:
        raise WikiValidationError(f"Unsupported schema_version: {schema_ver!r}")

    kind = _resolve_wiki_kind(raw.get("kind"))

    title = str(raw.get("title") or "").strip()
    summary = str(raw.get("summary") or "").strip()
    if not title:
        raise WikiValidationError("Delta requires non-empty 'title'")
    if not summary:
        raise WikiValidationError("Delta requires non-empty 'summary'")

    lane_id = str(raw.get("lane_id") or defs.get("lane_id") or "").strip()
    repo_name = str(raw.get("repo_name") or defs.get("repo_name") or "").strip()
    commit_sha = str(raw.get("commit_sha") or defs.get("commit_sha") or "").strip()
    source_machine = str(raw.get("source_machine") or defs.get("source_machine") or "").strip()

    raw_evidence = raw.get("raw_evidence")
    norm_evidence: dict[str, Any] | None = None
    if raw_evidence is not None:
        if not isinstance(raw_evidence, Mapping):
            raise WikiValidationError("raw_evidence must be an object")
        ev_slug = _validate_slug(raw_evidence.get("slug"), "raw_evidence.slug")
        ev_content = str(raw_evidence.get("content") or "").strip()
        if not ev_content:
            raise WikiValidationError("raw_evidence.content must be non-empty")
        norm_evidence = {
            "slug": ev_slug,
            "content": ev_content,
        }

    source_page = raw.get("source_page")
    norm_source: dict[str, Any] | None = None
    if source_page is not None:
        if not isinstance(source_page, Mapping):
            raise WikiValidationError("source_page must be an object")
        sp_slug = _validate_slug(source_page.get("slug"), "source_page.slug")
        sp_title = str(source_page.get("title") or title).strip()
        sp_status = str(source_page.get("status") or "stable").strip()
        if sp_status not in ("stub", "growing", "stable"):
            raise WikiValidationError(f"Invalid source_page.status: {sp_status!r}")
        sp_tags = _clean_str_list(source_page.get("tags"), "source_page.tags")
        sp_summary = _clean_str_list(source_page.get("summary_bullets"), "source_page.summary_bullets")
        if not sp_summary:
            sp_summary = [summary]
        sp_claims = _clean_str_list(source_page.get("key_claims"), "source_page.key_claims")
        sp_quotes = _clean_str_list(source_page.get("quotes"), "source_page.quotes")
        sp_questions = _clean_str_list(source_page.get("open_questions"), "source_page.open_questions")
        sp_related = [_validate_slug(r, "source_page.related") for r in (source_page.get("related") or [])]
        sp_index_summary = str(source_page.get("index_summary") or summary).strip()
        sp_source_path = str(source_page.get("source_path") or "").strip()
        if not sp_source_path and norm_evidence is not None:
            sp_source_path = f"RW/raw-evidence/{norm_evidence['slug']}.md"
        if sp_source_path:
            sp_source_path = _validate_rel_wiki_path(sp_source_path, "source_page.source_path")
        norm_source = {
            "slug": sp_slug,
            "title": sp_title,
            "status": sp_status,
            "tags": sp_tags,
            "summary_bullets": sp_summary,
            "key_claims": sp_claims,
            "quotes": sp_quotes,
            "open_questions": sp_questions,
            "related": sp_related,
            "index_summary": sp_index_summary,
            "source_path": sp_source_path,
        }

    raw_topics = raw.get("topic_updates") or []
    if not isinstance(raw_topics, Sequence) or isinstance(raw_topics, (str, bytes)):
        raise WikiValidationError("topic_updates must be a list")

    norm_topics: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_topics):
        if not isinstance(entry, Mapping):
            raise WikiValidationError(f"topic_updates[{idx}] must be an object")
        cat = str(entry.get("category") or "topics").strip()
        if cat not in VALID_TOPIC_CATEGORIES:
            raise WikiValidationError(f"Invalid topic_updates[{idx}].category: {cat!r}")
        t_slug = _validate_slug(entry.get("slug"), f"topic_updates[{idx}].slug")
        t_title = str(entry.get("title") or t_slug.replace("-", " ").title()).strip()
        t_section = str(entry.get("section") or "Updates").strip() or "Updates"
        t_bullets = _clean_str_list(entry.get("bullets"), f"topic_updates[{idx}].bullets")
        if not t_bullets:
            raise WikiValidationError(f"topic_updates[{idx}].bullets must be non-empty")
        t_tags = _clean_str_list(entry.get("tags"), f"topic_updates[{idx}].tags")
        t_related = [_validate_slug(r, f"topic_updates[{idx}].related") for r in (entry.get("related") or [])]
        t_conflict = _clean_str_list(entry.get("conflict_notes"), f"topic_updates[{idx}].conflict_notes")
        t_status = str(entry.get("status") or "growing").strip()
        if t_status not in ("stub", "growing", "stable"):
            raise WikiValidationError(f"Invalid topic_updates[{idx}].status: {t_status!r}")
        t_index_summary = str(entry.get("index_summary") or summary).strip()
        norm_topics.append(
            {
                "category": cat,
                "slug": t_slug,
                "title": t_title,
                "section": t_section,
                "bullets": t_bullets,
                "tags": t_tags,
                "related": t_related,
                "conflict_notes": t_conflict,
                "status": t_status,
                "index_summary": t_index_summary,
                "update_index_summary": bool(entry.get("update_index_summary", False)),
            }
        )

    if norm_source is None and not norm_topics:
        raise WikiValidationError("Delta must include 'source_page' or non-empty 'topic_updates'")

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "lane_id": lane_id,
        "source_machine": source_machine,
        "repo_name": repo_name,
        "commit_sha": commit_sha,
        "title": title,
        "summary": summary,
        "raw_evidence": norm_evidence,
        "source_page": norm_source,
        "topic_updates": norm_topics,
    }

    receipt_id = str(raw.get("receipt_id") or "").strip()
    if not receipt_id:
        if lane_id and commit_sha:
            receipt_id = f"{lane_id}:{commit_sha[:12]}"
        else:
            hash_payload = {k: v for k, v in normalized.items() if k != "kind" or kind != DEFAULT_WIKI_KIND}
            canonical = json.dumps(hash_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            receipt_id = "sha256:" + hashlib.sha256(canonical).hexdigest()[:16]
    normalized["receipt_id"] = receipt_id
    return normalized


def encode_delta_b64(payload: Mapping[str, Any]) -> str:
    raw_bytes = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(raw_bytes, level=9)
    return base64.urlsafe_b64encode(compressed).decode("ascii")


def decode_delta_b64(b64_text: str) -> dict[str, Any]:
    try:
        compressed = base64.urlsafe_b64decode(b64_text.encode("ascii"))
        raw_bytes = zlib.decompress(compressed)
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise WikiValidationError(f"Invalid payload-b64: {exc}") from exc
    if not isinstance(data, dict):
        raise WikiValidationError("Decoded payload-b64 must be a JSON object")
    return data


def _format_yaml_scalar(value: str) -> str:
    text = str(value).strip()
    if any(tok in text for tok in (": ", " #", "{", "}", "[", "]")) or text.startswith(("'", '"', "-", ">", "|")):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _format_yaml_list(items: Sequence[str]) -> str:
    if not items:
        return "[]"
    return "[" + ", ".join(items) + "]"


def _parse_yaml_list(raw: str) -> list[str]:
    text = raw.strip()
    if not text or text == "[]":
        return []
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [part.strip().strip("'\"") for part in inner.split(",") if part.strip()]
    return [text.strip("'\"")]


def _split_frontmatter(text: str) -> tuple[dict[str, str], list[str], str]:
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, [], text
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {}, [], text
    fm: dict[str, str] = {}
    order: list[str] = []
    for line in lines[1:end_idx]:
        if ":" in line:
            k, v = line.split(":", 1)
            key = k.strip()
            fm[key] = v.strip()
            order.append(key)
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return fm, order, body


def _render_frontmatter(fm: Mapping[str, str], order: Sequence[str]) -> str:
    seen: set[str] = set()
    lines = ["---"]
    for key in order:
        if key in fm and key not in seen:
            lines.append(f"{key}: {fm[key]}")
            seen.add(key)
    for key, val in fm.items():
        if key not in seen:
            lines.append(f"{key}: {val}")
    lines.append("---")
    return "\n".join(lines)


def _normalize_markdown(text: str) -> str:
    out_lines: list[str] = []
    prev_blank = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        is_blank = line == ""
        if is_blank and prev_blank:
            continue
        out_lines.append(line)
        prev_blank = is_blank
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return "\n".join(out_lines) + "\n"


def _is_blank_line_after(text: str, nl_pos: int) -> bool:
    n = len(text)
    pos = nl_pos + 1
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    return pos < n and text[pos] in ("\n", "\r")


def _find_inline_code_end(text: str, start: int) -> int | None:
    n = len(text)
    tick_end = start
    while tick_end < n and text[tick_end] == "`":
        tick_end += 1
    tick_len = tick_end - start
    pos = tick_end
    while pos < n:
        ch = text[pos]
        if ch == "\n" and _is_blank_line_after(text, pos):
            return None
        if ch == "`":
            run_end = pos
            while run_end < n and text[run_end] == "`":
                run_end += 1
            if run_end - pos == tick_len:
                return run_end
            pos = run_end
            continue
        pos += 1
    return None


def _match_markdown_link(text: str, start: int) -> int | None:
    n = len(text)
    pos = start
    if pos < n and text[pos] == "!":
        pos += 1
    if pos >= n or text[pos] != "[":
        return None
    pos += 1
    bracket_depth = 1
    while pos < n and bracket_depth > 0:
        ch = text[pos]
        if ch == "\\":
            pos += 2
            continue
        if ch == "`":
            end_code = _find_inline_code_end(text, pos)
            pos = end_code if end_code is not None else pos + 1
            continue
        if ch == "\n" and _is_blank_line_after(text, pos):
            return None
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
        pos += 1
    if bracket_depth != 0 or pos >= n or text[pos] != "(":
        return None
    pos += 1
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    if pos >= n:
        return None
    if text[pos] == "<":
        pos += 1
        while pos < n and text[pos] != ">":
            if text[pos] == "\\":
                pos += 2
                continue
            if text[pos] == "\n":
                return None
            pos += 1
        if pos >= n or text[pos] != ">":
            return None
        pos += 1
    else:
        paren_depth = 0
        while pos < n:
            ch = text[pos]
            if ch == "\\":
                pos += 2
                continue
            if ch == "(":
                paren_depth += 1
                pos += 1
                continue
            if ch == ")":
                if paren_depth == 0:
                    return pos + 1
                paren_depth -= 1
                pos += 1
                continue
            if ch in (" ", "\t", "\n", "\r"):
                break
            pos += 1
    while pos < n and text[pos] in (" ", "\t", "\n", "\r"):
        if text[pos] == "\n" and _is_blank_line_after(text, pos):
            return None
        pos += 1
    if pos >= n:
        return None
    if text[pos] == ")":
        return pos + 1
    if text[pos] in ('"', "'", "("):
        quote = ")" if text[pos] == "(" else text[pos]
        pos += 1
        while pos < n and text[pos] != quote:
            if text[pos] == "\\":
                pos += 2
                continue
            if text[pos] == "\n" and _is_blank_line_after(text, pos):
                return None
            pos += 1
        if pos >= n or text[pos] != quote:
            return None
        pos += 1
        while pos < n and text[pos] in (" ", "\t", "\n", "\r"):
            if text[pos] == "\n" and _is_blank_line_after(text, pos):
                return None
            pos += 1
        if pos < n and text[pos] == ")":
            return pos + 1
    return None


def _trim_bare_url(url: str) -> str:
    trimmed = url
    while trimmed:
        last = trimmed[-1]
        if last in _URL_TRAILING_PUNCT:
            trimmed = trimmed[:-1]
            continue
        opener = _URL_CLOSING_DELIMS.get(last)
        if opener is not None and trimmed.count(last) > trimmed.count(opener):
            trimmed = trimmed[:-1]
            continue
        break
    return trimmed


def _sanitize_prose_chunk(chunk: str) -> str:
    out: list[str] = []
    n = len(chunk)
    i = 0
    at_line_start = True

    while i < n:
        if at_line_start:
            ref_m = REF_LINK_DEF_RE.match(chunk, i)
            if ref_m is not None:
                out.append(ref_m.group(0))
                i = ref_m.end()
                at_line_start = False
                continue

        ch = chunk[i]
        if ch == "\n":
            out.append(ch)
            i += 1
            at_line_start = True
            continue

        if ch == "<" and chunk.startswith("<!--", i):
            end_comment = chunk.find("-->", i + 4)
            if end_comment == -1:
                out.append(chunk[i:])
                break
            out.append(chunk[i : end_comment + 3])
            i = end_comment + 3
            at_line_start = False
            continue

        if ch == "`":
            end_code = _find_inline_code_end(chunk, i)
            if end_code is not None:
                out.append(chunk[i:end_code])
                i = end_code
            else:
                run_end = i
                while run_end < n and chunk[run_end] == "`":
                    run_end += 1
                out.append(chunk[i:run_end])
                i = run_end
            at_line_start = False
            continue

        if ch == "[" and chunk.startswith("[[", i):
            nl = chunk.find("\n", i + 2)
            end_wl = chunk.find("]]", i + 2)
            if end_wl != -1 and (nl == -1 or end_wl < nl):
                out.append(chunk[i : end_wl + 2])
                i = end_wl + 2
                at_line_start = False
                continue

        if ch in ("!", "["):
            link_end = _match_markdown_link(chunk, i)
            if link_end is not None:
                out.append(chunk[i:link_end])
                i = link_end
                at_line_start = False
                continue

        if ch == "<":
            auto_m = AUTOLINK_RE.match(chunk, i)
            if auto_m is not None:
                out.append(auto_m.group(0))
                i = auto_m.end()
                at_line_start = False
                continue
            ph_m = BARE_PLACEHOLDER_RE.match(chunk, i)
            if ph_m is not None:
                out.append(f"`{ph_m.group(0)}`")
                i = ph_m.end()
                at_line_start = False
                continue

        if ch in ("h", "H") and (i == 0 or not (chunk[i - 1].isalnum() or chunk[i - 1] == "_")):
            url_m = BARE_URL_RE.match(chunk, i)
            if url_m is not None:
                trimmed = _trim_bare_url(url_m.group(0))
                if "://" in trimmed and trimmed.split("://", 1)[1]:
                    out.append(f"`{trimmed}`")
                    i = url_m.start() + len(trimmed)
                    at_line_start = False
                    continue

        out.append(ch)
        i += 1
        at_line_start = False

    return "".join(out)


def _split_fenced_blocks(text: str) -> list[tuple[bool, str]]:
    chunks: list[tuple[bool, str]] = []
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    close_re: re.Pattern[str] | None = None

    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if not in_fence:
            m = FENCE_OPEN_RE.match(body)
            if m is not None:
                marker = m.group(2)
                info = m.group(3)
                if marker[0] != "`" or "`" not in info:
                    if buf:
                        chunks.append((False, "".join(buf)))
                        buf = []
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    close_re = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
                    buf.append(line)
                    continue
            buf.append(line)
        else:
            buf.append(line)
            if close_re is not None and close_re.match(body):
                chunks.append((True, "".join(buf)))
                buf = []
                in_fence = False
                fence_char = ""
                fence_len = 0
                close_re = None

    if buf:
        chunks.append((in_fence, "".join(buf)))
    return chunks


def sanitize_markdown_text(text: str) -> str:
    if not text:
        return text
    parts: list[str] = []
    for is_fenced, chunk in _split_fenced_blocks(text):
        parts.append(chunk if is_fenced else _sanitize_prose_chunk(chunk))
    return "".join(parts)


def _sanitize_field(text: str, stats: dict[str, bool] | None = None) -> str:
    cleaned = sanitize_markdown_text(text)
    if stats is not None and cleaned != text:
        stats["sanitized"] = True
    return cleaned


_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")


def _scan_markdown_headings(lines: Sequence[str]) -> list[tuple[int, int, str]]:
    """Return (line_idx, level, text) for ATX headings outside fenced code blocks."""
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    close_re: re.Pattern[str] | None = None
    for idx, line in enumerate(lines):
        if not in_fence:
            fm = FENCE_OPEN_RE.match(line)
            if fm is not None:
                marker = fm.group(2)
                info = fm.group(3)
                if marker[0] != "`" or "`" not in info:
                    in_fence = True
                    close_re = re.compile(
                        rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*$"
                    )
                    continue
            hm = _ATX_HEADING_RE.match(line)
            if hm is not None:
                headings.append((idx, len(hm.group(1)), hm.group(2).strip()))
        else:
            if close_re is not None and close_re.match(line):
                in_fence = False
                close_re = None
    return headings


def _ensure_section_bullets(body: str, section: str, bullets: Sequence[str]) -> str:
    target_section = section.strip()
    heading = f"## {target_section}"
    lines = body.splitlines()
    headings = _scan_markdown_headings(lines)

    sec_idx = -1
    sec_level = 2
    target_cf = target_section.casefold()
    # Prefer exact `## <section>` match first, then case-insensitive match across H2..H6
    # so existing `### <section>` subsections are updated in place instead of creating
    # a duplicate `## <section>` heading (MD024/no-duplicate-heading).
    for idx, level, text in headings:
        if level == 2 and text == target_section:
            sec_idx = idx
            sec_level = level
            break
    if sec_idx == -1:
        for idx, level, text in headings:
            if level >= 2 and text.casefold() == target_cf:
                sec_idx = idx
                sec_level = level
                break

    formatted_bullets = [b if b.startswith("- ") else f"- {b}" for b in bullets]

    if sec_idx != -1:
        end_idx = len(lines)
        for idx, level, _text in headings:
            if idx > sec_idx and level <= sec_level:
                end_idx = idx
                break
        sec_lines = lines[sec_idx + 1 : end_idx]
        non_empty = [ln.strip() for ln in sec_lines if ln.strip()]
        if non_empty in (["None."], ["- None."]):
            lines = lines[: sec_idx + 1] + [""] + lines[end_idx:]
            end_idx = sec_idx + 2
        existing = {line.strip() for line in lines[sec_idx + 1 : end_idx] if line.strip()}
        to_add = [b for b in formatted_bullets if b.strip() not in existing]
        if not to_add:
            return "\n".join(lines)
        insert_at = end_idx
        while insert_at > sec_idx + 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        prefix = lines[:insert_at]
        if insert_at == sec_idx + 1:
            prefix.append("")
        elif not prefix[-1].lstrip().startswith(("- ", "* ")):
            prefix.append("")
        suffix = lines[insert_at:]
        if suffix and suffix[0].strip() != "":
            suffix = [""] + suffix
        return "\n".join(prefix + to_add + suffix)

    # Avoid MD024 if the requested section text duplicates an existing H1 title.
    h1_titles = {text.casefold() for _idx, level, text in headings if level == 1}
    if target_cf in h1_titles:
        candidates = ["Updates", "Additional updates"] + [f"Updates {n}" for n in range(2, len(h1_titles) + 4)]
        fallback = next(c for c in candidates if c.casefold() not in h1_titles)
        return _ensure_section_bullets(body, fallback, bullets)

    anchor_names = {"conflict", "open questions", "related", "sources"}
    insert_at = len(lines)
    for idx, level, text in headings:
        if level == 2 and text.casefold() in anchor_names:
            insert_at = idx
            break
    prefix = lines[:insert_at]
    while prefix and prefix[-1].strip() == "":
        prefix.pop()
    suffix = lines[insert_at:]
    new_block = ([""] if prefix else []) + [heading, ""] + formatted_bullets
    if suffix and suffix[0].strip() != "":
        new_block.append("")
    return "\n".join(prefix + new_block + suffix)


def _bullet_line(text: str) -> str:
    s = str(text).strip()
    return s if s.startswith("- ") else f"- {s}"


def _render_source_page(
    sp: Mapping[str, Any],
    today: str,
    *,
    stats: dict[str, bool] | None = None,
) -> str:
    fm: dict[str, str] = {
        "type": "source",
        "title": _format_yaml_scalar(sp["title"]),
        "created": today,
        "updated": today,
        "status": sp["status"],
        "sources": "[]",
        "tags": _format_yaml_list(sp["tags"]),
    }
    if sp.get("source_path"):
        fm["source_path"] = sp["source_path"]
    order = ["type", "title", "created", "updated", "status", "sources", "tags", "source_path"]

    safe_title = _sanitize_field(str(sp["title"]), stats)
    safe_summary = [_sanitize_field(str(b), stats) for b in sp["summary_bullets"]]
    parts: list[str] = [_render_frontmatter(fm, order), "", f"# {safe_title}", "", "## Summary", ""]
    parts.extend(_bullet_line(b) for b in safe_summary)
    parts.extend(["", "## Key claims", ""])
    if sp["key_claims"]:
        parts.extend(_bullet_line(_sanitize_field(str(c), stats)) for c in sp["key_claims"])
    else:
        parts.append(_bullet_line(safe_summary[0]))
    parts.extend(["", "## Quotes", ""])
    if sp["quotes"]:
        parts.extend(f"> {_sanitize_field(str(q), stats)}" for q in sp["quotes"])
    else:
        parts.append("None.")
    parts.extend(["", "## Open questions", ""])
    if sp["open_questions"]:
        parts.extend(_bullet_line(_sanitize_field(str(q), stats)) for q in sp["open_questions"])
    else:
        parts.append("None.")
    parts.extend(["", "## Related", ""])
    if sp["related"]:
        parts.extend(f"- [[{r}]]" for r in sp["related"])
    else:
        parts.append("None.")
    parts.extend(["", "## Sources", ""])
    if sp.get("source_path"):
        raw_ref = sp["source_path"][:-3] if sp["source_path"].endswith(".md") else sp["source_path"]
        parts.append(f"- [[{raw_ref}]] — archived raw evidence for this source.")
    else:
        parts.append("- Recorded from verified Factory closeout delta.")
    return _normalize_markdown("\n".join(parts))


def _update_or_create_topic_page(
    page_path: Path,
    entry: Mapping[str, Any],
    *,
    source_slug: str | None,
    today: str,
    stats: dict[str, bool] | None = None,
) -> str:
    page_type = CATEGORY_TO_TYPE[entry["category"]]
    safe_section = _sanitize_field(str(entry["section"]), stats)
    safe_bullets = [_sanitize_field(str(b), stats) for b in entry["bullets"]]
    safe_conflicts = [_sanitize_field(str(c), stats) for c in entry["conflict_notes"]]
    if page_path.exists():
        raw_text = page_path.read_text(encoding="utf-8")
        fm, order, body = _split_frontmatter(raw_text)
        if not fm:
            fm = {
                "type": page_type,
                "title": entry["title"],
                "created": today,
                "updated": today,
                "status": entry["status"],
                "sources": "[]",
                "tags": "[]",
            }
            order = ["type", "title", "created", "updated", "status", "sources", "tags"]
        fm["updated"] = today
        sources = _parse_yaml_list(fm.get("sources", "[]"))
        if source_slug and source_slug not in sources:
            sources.append(source_slug)
        fm["sources"] = _format_yaml_list(sources)
        tags = _parse_yaml_list(fm.get("tags", "[]"))
        for t in entry["tags"]:
            if t not in tags:
                tags.append(t)
        fm["tags"] = _format_yaml_list(tags)

        body = _ensure_section_bullets(body, safe_section, safe_bullets)
        if safe_conflicts:
            body = _ensure_section_bullets(body, "Conflict", safe_conflicts)
        rel_bullets = [f"[[{r}]]" for r in entry["related"]]
        if rel_bullets:
            body = _ensure_section_bullets(body, "Related", rel_bullets)
        return _normalize_markdown(_render_frontmatter(fm, order) + "\n\n" + body)

    sources = [source_slug] if source_slug else []
    fm = {
        "type": page_type,
        "title": _format_yaml_scalar(entry["title"]),
        "created": today,
        "updated": today,
        "status": entry["status"],
        "sources": _format_yaml_list(sources),
        "tags": _format_yaml_list(entry["tags"]),
    }
    order = ["type", "title", "created", "updated", "status", "sources", "tags"]
    safe_title = _sanitize_field(str(entry["title"]), stats)
    parts = [
        _render_frontmatter(fm, order),
        "",
        f"# {safe_title}",
        "",
        f"## {safe_section}",
        "",
    ]
    parts.extend(b if b.startswith("- ") else f"- {b}" for b in safe_bullets)
    if safe_conflicts:
        parts.extend(["", "## Conflict", ""])
        parts.extend(c if c.startswith("- ") else f"- {c}" for c in safe_conflicts)
    parts.extend(["", "## Open questions", "", "None.", "", "## Related", ""])
    if entry["related"]:
        parts.extend(f"- [[{r}]]" for r in entry["related"])
    else:
        parts.append("None.")
    if source_slug:
        parts.extend(["", "## Sources", "", f"- [[{source_slug}]]"])
    return _normalize_markdown("\n".join(parts))


def _count_category_pages(rw_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for cat in ("sources", "topics", "entities", "synthesis"):
        cat_dir = rw_dir / cat
        if cat_dir.is_dir():
            counts[cat] = sum(1 for p in cat_dir.iterdir() if p.is_file() and p.suffix == ".md")
        else:
            counts[cat] = 0
    return counts


def _truncate_index_summary(summary: str, max_len: int = INDEX_SUMMARY_MAX_LEN) -> str:
    collapsed = re.sub(r"\s+", " ", summary).strip()
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    budget = max(1, max_len - 3)
    cut = collapsed[:budget]
    if budget < len(collapsed) and not collapsed[budget].isspace():
        sp = cut.rfind(" ")
        if sp > 0:
            cut = cut[:sp]
    while True:
        prev = cut
        if cut.count("`") % 2 == 1:
            last_tick = cut.rfind("`")
            if last_tick != -1:
                cut = cut[:last_tick]
        last_open = cut.rfind("[[")
        last_close = cut.rfind("]]")
        if last_open != -1 and last_open > last_close:
            cut = cut[:last_open]
        cut = re.sub(r"[\s,;:—–\-/]+$", "", cut)
        if cut == prev:
            break
    if not cut:
        return "..."
    return f"{cut}..."


def _format_index_bullet(
    slug: str,
    summary: str,
    *,
    stats: dict[str, bool] | None = None,
    max_line_len: int = INDEX_SUMMARY_MAX_LEN,
) -> str:
    safe_summary = _sanitize_field(str(summary), stats)
    prefix = f"- [[{slug}]] — "
    summary_budget = max(16, max_line_len - len(prefix))
    truncated = _truncate_index_summary(safe_summary, summary_budget)
    return f"{prefix}{truncated}"


def _apply_entries_to_index_lines(
    lines: list[str],
    entries: Sequence[tuple[str, str, str, bool]],
    counts: Mapping[str, int],
    *,
    stats: dict[str, bool] | None = None,
) -> list[str]:
    out = list(lines)
    for cat, slug, summary, force_update in entries:
        heading_prefix = f"## {CATEGORY_TO_HEADING[cat]}"
        bullet_prefix = f"- [[{slug}]]"

        sec_idx = -1
        for i, line in enumerate(out):
            if line.startswith(heading_prefix):
                sec_idx = i
                break
        if sec_idx == -1:
            bullet_line = _format_index_bullet(slug, summary, stats=stats)
            out.extend(["", f"{heading_prefix} ({counts[cat]})", "", bullet_line])
            continue

        end_idx = len(out)
        for i in range(sec_idx + 1, len(out)):
            if out[i].startswith("## "):
                end_idx = i
                break

        found_idx = -1
        for i in range(sec_idx + 1, end_idx):
            if out[i].strip().startswith(bullet_prefix):
                found_idx = i
                break

        if found_idx != -1:
            if force_update:
                out[found_idx] = _format_index_bullet(slug, summary, stats=stats)
        else:
            bullet_line = _format_index_bullet(slug, summary, stats=stats)
            insert_at = end_idx
            while insert_at > sec_idx + 1 and out[insert_at - 1].strip() == "":
                insert_at -= 1
            if insert_at == sec_idx + 1:
                out.insert(insert_at, "")
                insert_at += 1
            elif not out[insert_at - 1].lstrip().startswith(("- ", "* ")):
                out.insert(insert_at, "")
                insert_at += 1
            out.insert(insert_at, bullet_line)
    return out


def _update_index_counts_lines(
    lines: Sequence[str],
    counts: Mapping[str, int],
    *,
    update_status: bool = True,
) -> list[str]:
    updated_lines: list[str] = []
    heading_map = {f"## {CATEGORY_TO_HEADING[c]}": c for c in counts}
    for line in lines:
        replaced = False
        if update_status and line.startswith("**Status: ") and "sources ingested.**" in line:
            rest = line.split("sources ingested.**", 1)[1]
            updated_lines.append(f"**Status: {counts['sources']} sources ingested.**{rest}")
            replaced = True
        else:
            for h_prefix, cat in heading_map.items():
                if re.match(rf"^{re.escape(h_prefix)}\s*\(\d+\)\s*$", line.strip()):
                    updated_lines.append(f"{h_prefix} ({counts[cat]})")
                    replaced = True
                    break
        if not replaced:
            updated_lines.append(line)
    return updated_lines


def _update_index_md(
    rw_dir: Path,
    entries: Sequence[tuple[str, str, str, bool]],
    *,
    stats: dict[str, bool] | None = None,
) -> list[str]:
    index_path = rw_dir / "index.md"
    sources_index_path = rw_dir / "sources-index.md"
    split_mode = sources_index_path.is_file()

    if index_path.exists():
        text = index_path.read_text(encoding="utf-8")
    elif split_mode:
        text = (
            "# Wiki index\n\n"
            "**Status: 0 sources ingested.**\n\n"
            "## Topics (0)\n\n"
            "## Entities (0)\n\n"
            "## Synthesis (0)\n"
        )
    else:
        text = (
            "# Wiki index\n\n"
            "**Status: 0 sources ingested.**\n\n"
            "## Sources (0)\n\n"
            "## Topics (0)\n\n"
            "## Entities (0)\n\n"
            "## Synthesis (0)\n"
        )

    counts = _count_category_pages(rw_dir)
    if split_mode:
        source_entries = [e for e in entries if e[0] == "sources"]
        main_entries = [e for e in entries if e[0] != "sources"]
    else:
        source_entries = []
        main_entries = list(entries)

    main_lines = _apply_entries_to_index_lines(text.splitlines(), main_entries, counts, stats=stats)
    main_updated = _update_index_counts_lines(main_lines, counts, update_status=True)
    index_path.write_text(_normalize_markdown("\n".join(main_updated)), encoding="utf-8")
    touched_files = ["RW/index.md"]

    if split_mode:
        src_text = sources_index_path.read_text(encoding="utf-8")
        src_h_m = re.search(r"^## Sources\s*\((\d+)\)\s*$", src_text, re.MULTILINE)
        needs_src_update = bool(source_entries) or src_h_m is None or int(src_h_m.group(1)) != counts["sources"]
        if needs_src_update:
            src_lines = _apply_entries_to_index_lines(src_text.splitlines(), source_entries, counts, stats=stats)
            src_updated = _update_index_counts_lines(src_lines, counts, update_status=False)
            sources_index_path.write_text(_normalize_markdown("\n".join(src_updated)), encoding="utf-8")
            touched_files.append("RW/sources-index.md")

    return touched_files


def _parse_log_sections(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    in_fence = False
    close_re: re.Pattern[str] | None = None

    for line in text.splitlines():
        if not in_fence:
            fm = FENCE_OPEN_RE.match(line)
            if fm is not None:
                marker = fm.group(2)
                info = fm.group(3)
                if marker[0] != "`" or "`" not in info:
                    in_fence = True
                    close_re = re.compile(
                        rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*$"
                    )
                    if current_heading is None:
                        preamble.append(line)
                    else:
                        current_lines.append(line)
                    continue
            if line.startswith("## "):
                if current_heading is not None:
                    while current_lines and current_lines[-1] == "":
                        current_lines.pop()
                    sections.append((current_heading, current_lines))
                current_heading = line
                current_lines = [line]
                continue
        else:
            if close_re is not None and close_re.match(line):
                in_fence = False
                close_re = None

        if current_heading is None:
            preamble.append(line)
        else:
            current_lines.append(line)

    if current_heading is not None:
        while current_lines and current_lines[-1] == "":
            current_lines.pop()
        sections.append((current_heading, current_lines))
    while preamble and preamble[-1] == "":
        preamble.pop()
    return preamble, sections


def _rotate_log_in_worktree(
    wt: Path,
    *,
    before_month: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    if before_month is not None:
        cutoff = str(before_month).strip()
        if not MONTH_RE.match(cutoff):
            raise WikiValidationError(f"Invalid before_month {before_month!r}: expected YYYY-MM")
    else:
        cutoff = (now or datetime.now(timezone.utc)).strftime("%Y-%m")

    log_path = wt / "RW" / "log.md"
    if not log_path.is_file():
        return {
            "ok": True,
            "before_month": cutoff,
            "dry_run": bool(dry_run),
            "rotated": False,
            "rotated_months": [],
            "entries_archived": 0,
            "entries_remaining": 0,
            "archive_files": [],
            "changed_files": [],
        }

    text = log_path.read_text(encoding="utf-8")
    preamble, sections = _parse_log_sections(text)

    existing_archive_months: set[str] = set()
    archived_by_month: dict[str, list[list[str]]] = {}
    kept_entries: list[list[str]] = []

    for heading_line, block in sections:
        if re.match(r"^##\s+Archives\s*$", heading_line):
            for ln in block[1:]:
                am = LOG_ARCHIVE_LINK_RE.match(ln)
                if am is not None:
                    existing_archive_months.add(am.group(1))
            continue
        em = LOG_ENTRY_HEADING_RE.match(heading_line)
        if em is not None and em.group(1) < cutoff:
            archived_by_month.setdefault(em.group(1), []).append(block)
        else:
            kept_entries.append(block)

    if not archived_by_month:
        return {
            "ok": True,
            "before_month": cutoff,
            "dry_run": bool(dry_run),
            "rotated": False,
            "rotated_months": [],
            "entries_archived": 0,
            "entries_remaining": len(kept_entries),
            "archive_files": [],
            "changed_files": [],
        }

    rotated_months = sorted(archived_by_month)
    archive_files = [f"RW/logs/{m}.md" for m in rotated_months]
    entries_archived = sum(len(archived_by_month[m]) for m in rotated_months)

    if not dry_run:
        logs_dir = wt / "RW" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        for month in rotated_months:
            arch_path = logs_dir / f"{month}.md"
            new_chunk = "\n\n".join("\n".join(block) for block in archived_by_month[month])
            if arch_path.exists():
                existing_arch = arch_path.read_text(encoding="utf-8").rstrip("\r\n")
                if existing_arch:
                    arch_content = f"{existing_arch}\n\n{new_chunk}\n"
                else:
                    arch_content = f"# Wiki log archive — {month}\n\n{new_chunk}\n"
            else:
                arch_content = f"# Wiki log archive — {month}\n\n{new_chunk}\n"
            arch_path.write_text(arch_content, encoding="utf-8")

        all_archive_months = sorted(existing_archive_months | set(rotated_months))
        parts: list[str] = []
        if preamble:
            parts.append("\n".join(preamble))
        archive_lines = ["## Archives", ""] + [
            f"- [[RW/logs/{m}]] — archived log entries for {m}" for m in all_archive_months
        ]
        parts.append("\n".join(archive_lines))
        for block in kept_entries:
            parts.append("\n".join(block))
        log_path.write_text("\n\n".join(parts) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "before_month": cutoff,
        "dry_run": bool(dry_run),
        "rotated": True,
        "rotated_months": rotated_months,
        "entries_archived": entries_archived,
        "entries_remaining": len(kept_entries),
        "archive_files": archive_files,
        "changed_files": ["RW/log.md", *archive_files],
    }


def rotate_wiki_log(
    wiki_dir: Path | None = None,
    *,
    cfg: WikiHubConfig | None = None,
    before_month: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    target_dir = Path(wiki_dir).expanduser() if wiki_dir is not None else (cfg or load_wiki_config()).wiki_dir
    if before_month is not None:
        cutoff_check = str(before_month).strip()
        if not MONTH_RE.match(cutoff_check):
            raise WikiValidationError(f"Invalid before_month {before_month!r}: expected YYYY-MM")

    logs_dir = target_dir / "RW" / "logs"
    logs_dir_existed = logs_dir.exists()
    snapshots: dict[Path, bytes | None] = {}
    if not dry_run:
        preview = _rotate_log_in_worktree(target_dir, before_month=before_month, dry_run=True, now=now)
        for rel in preview["changed_files"]:
            p = target_dir / rel
            snapshots[p] = p.read_bytes() if p.exists() else None

    res = _rotate_log_in_worktree(target_dir, before_month=before_month, dry_run=dry_run, now=now)
    preexisting_warnings: list[str] = []
    lint_checked = False
    if not dry_run and res["changed_files"]:
        try:
            lint_res = _lint_wiki_targets_scoped(
                target_dir,
                res["changed_files"],
                run_markdownlint=run_markdownlint,
            )
            lint_checked = True
            preexisting_warnings = list(lint_res.get("preexisting_errors", []))
            if not lint_res["ok"]:
                raise WikiValidationError(
                    "markdownlint-cli2 failed on log rotation: "
                    + "\n".join(lint_res["blocking_errors"])[:800]
                )
        except Exception:
            for p, old_bytes in snapshots.items():
                if old_bytes is None:
                    if p.exists():
                        p.unlink()
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(old_bytes)
            if not logs_dir_existed and logs_dir.is_dir():
                try:
                    logs_dir.rmdir()
                except OSError:
                    pass
            raise

    res["wiki_dir"] = str(target_dir)
    res["lint_checked"] = lint_checked
    res["preexisting_lint_warnings"] = preexisting_warnings
    return res


def _append_log_entry(log_path: Path, entry_lines: Sequence[str]) -> None:
    existing = log_path.read_text(encoding="utf-8") if log_path.exists() else "# Wiki log\n"
    existing_clean = existing.rstrip("\r\n")
    block = _normalize_markdown("\n".join(entry_lines))
    combined = (existing_clean + "\n\n" + block) if existing_clean else block
    log_path.write_text(combined, encoding="utf-8")


def _apply_delta_to_worktree_with_stats(
    wt: Path,
    delta: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[list[str], bool]:
    ts = now or datetime.now(timezone.utc)
    today = ts.strftime("%Y-%m-%d")
    stamp = ts.strftime("%Y-%m-%d %H:%M")

    stats = {"sanitized": False}
    rw_dir = wt / "RW"
    rw_dir.mkdir(parents=True, exist_ok=True)
    touched: list[str] = []
    index_entries: list[tuple[str, str, str, bool]] = []

    raw_ev = delta.get("raw_evidence")
    if isinstance(raw_ev, Mapping):
        ev_dir = rw_dir / "raw-evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        ev_rel = f"RW/raw-evidence/{raw_ev['slug']}.md"
        safe_ev = _sanitize_field(str(raw_ev["content"]), stats)
        (wt / ev_rel).write_text(_normalize_markdown(safe_ev), encoding="utf-8")
        touched.append(ev_rel)

    sp = delta.get("source_page")
    source_slug: str | None = None
    if isinstance(sp, Mapping):
        source_slug = str(sp["slug"])
        src_dir = rw_dir / "sources"
        src_dir.mkdir(parents=True, exist_ok=True)
        src_rel = f"RW/sources/{source_slug}.md"
        (wt / src_rel).write_text(_render_source_page(sp, today, stats=stats), encoding="utf-8")
        touched.append(src_rel)
        index_entries.append(("sources", source_slug, str(sp["index_summary"]), True))

    for topic in delta.get("topic_updates") or []:
        cat = str(topic["category"])
        t_slug = str(topic["slug"])
        cat_dir = rw_dir / cat
        cat_dir.mkdir(parents=True, exist_ok=True)
        t_rel = f"RW/{cat}/{t_slug}.md"
        page_path = wt / t_rel
        rendered = _update_or_create_topic_page(
            page_path,
            topic,
            source_slug=source_slug,
            today=today,
            stats=stats,
        )
        page_path.write_text(rendered, encoding="utf-8")
        if t_rel not in touched:
            touched.append(t_rel)
        index_entries.append(
            (cat, t_slug, str(topic["index_summary"]), bool(topic.get("update_index_summary", False)))
        )

    for idx_rel in _update_index_md(rw_dir, index_entries, stats=stats):
        if idx_rel not in touched:
            touched.append(idx_rel)

    log_path = rw_dir / "log.md"
    if log_path.is_file():
        rot = _rotate_log_in_worktree(wt, before_month=ts.strftime("%Y-%m"), dry_run=False, now=ts)
        for arch_rel in rot["archive_files"]:
            if arch_rel not in touched:
                touched.append(arch_rel)

    kind = _resolve_wiki_kind(delta.get("kind"))
    touched_csv = ", ".join(touched + ["RW/log.md"])
    safe_title = _sanitize_field(str(delta["title"]), stats)
    safe_summary = _sanitize_field(str(delta["summary"]), stats)
    _append_log_entry(
        log_path,
        [
            f"## [{stamp}] {kind} | {safe_title}",
            "",
            f"- touched: {touched_csv}",
            f"- notes: {safe_summary}",
        ],
    )
    if "RW/log.md" not in touched:
        touched.append("RW/log.md")
    return touched, stats["sanitized"]


def apply_delta_to_worktree(
    wt: Path,
    delta: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> list[str]:
    touched, _ = _apply_delta_to_worktree_with_stats(wt, delta, now=now)
    return touched


def _strip_code_from_markdown(text: str) -> str:
    without_fenced = FENCED_CODE_RE.sub("", text)
    return INLINE_CODE_RE.sub("", without_fenced)


def _resolve_wikilink_target(wt: Path, target: str) -> bool:
    clean = target.split("|", 1)[0].split("#", 1)[0].strip()
    if not clean:
        return True
    if clean in ("SCHEMA", "AGENTS"):
        return (wt / f"{clean}.md").exists()
    rel = clean if clean.endswith(".md") else f"{clean}.md"
    if (wt / rel).exists():
        return True
    if "/" not in clean:
        rw_dir = wt / "RW"
        for sub in ("sources", "topics", "entities", "synthesis", "raw-evidence"):
            if (rw_dir / sub / f"{clean}.md").exists():
                return True
        if (rw_dir / f"{clean}.md").exists():
            return True
    return False


def _default_markdownlint_runner(wt: Path, files: Sequence[str]) -> tuple[bool, str]:
    ml_bin = find_markdownlint()
    if ml_bin is None or not files:
        return True, ""
    cmd = [ml_bin, *files]
    proc = subprocess.run(
        cmd,
        cwd=str(wt),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip()
        return False, msg or f"markdownlint-cli2 exited {proc.returncode}"
    return True, ""


def _changed_lines_vs_head(wt: Path, rel: str) -> set[int] | None:
    proc = _run_git(["show", f"HEAD:{rel}"], cwd=wt, timeout_s=10.0)
    target = wt / rel
    if not target.exists():
        return None
    new_lines = [ln.rstrip() for ln in target.read_text(encoding="utf-8").splitlines()]
    if rel.startswith("RW/logs/"):
        log_proc = _run_git(["show", "HEAD:RW/log.md"], cwd=wt, timeout_s=10.0)
        log_head_lines = (
            {ln.rstrip() for ln in log_proc.stdout.splitlines()}
            if log_proc.returncode == 0
            else set()
        )
        if proc.returncode != 0:
            if not log_head_lines:
                return None
            return {
                idx + 1
                for idx, line in enumerate(new_lines)
                if line not in log_head_lines
            }
        old_lines = [ln.rstrip() for ln in proc.stdout.splitlines()]
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        changed: set[int] = set()
        for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
            if tag in ("insert", "replace"):
                for ln_no in range(j1 + 1, j2 + 1):
                    if new_lines[ln_no - 1] not in log_head_lines:
                        changed.add(ln_no)
        return changed
    if proc.returncode != 0:
        return None
    old_lines = [ln.rstrip() for ln in proc.stdout.splitlines()]
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    changed = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


def _parse_markdownlint_diagnostics(raw_output: str) -> tuple[list[tuple[str, int, str]], list[str]]:
    parsed: list[tuple[str, int, str]] = []
    non_diag: list[str] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = MARKDOWNLINT_DIAG_RE.match(line)
        if match:
            rel_path = match.group(1).replace("\\", "/")
            while rel_path.startswith("./"):
                rel_path = rel_path[2:]
            parsed.append((rel_path, int(match.group(2)), line))
        else:
            non_diag.append(line)
    if parsed:
        unparsed = [ln for ln in non_diag if not MARKDOWNLINT_BANNER_RE.match(ln)]
    else:
        unparsed = non_diag
    return parsed, unparsed


def _lint_wiki_targets_scoped(
    wt: Path,
    lint_targets: Sequence[str],
    *,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    linter = run_markdownlint or _default_markdownlint_runner
    lint_ok, lint_err = linter(wt, lint_targets)
    if lint_ok:
        return {"ok": True, "blocking_errors": [], "preexisting_errors": []}
    parsed, unparsed = _parse_markdownlint_diagnostics(lint_err)
    blocking = list(unparsed)
    preexisting: list[str] = []
    changed_map = {rel: _changed_lines_vs_head(wt, rel) for rel in lint_targets}
    for rel_path, line_no, raw_line in parsed:
        changed = changed_map.get(rel_path)
        if rel_path not in changed_map or changed is None or line_no in changed:
            blocking.append(raw_line)
        else:
            preexisting.append(raw_line)
    if not blocking and not preexisting:
        blocking.append(lint_err.strip()[:800] or "markdownlint-cli2 failed")
    return {
        "ok": len(blocking) == 0,
        "blocking_errors": blocking,
        "preexisting_errors": preexisting,
    }


def preflight_wiki_delta_markdown(
    delta: Mapping[str, Any],
    *,
    cfg: WikiHubConfig | None = None,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    conf = cfg or load_wiki_config()
    with tempfile.TemporaryDirectory(prefix="factory-wiki-preflight-") as tmp_dir:
        tmp_wt = Path(tmp_dir)
        src_cfg = conf.wiki_dir / ".markdownlint-cli2.jsonc"
        if src_cfg.is_file():
            (tmp_wt / ".markdownlint-cli2.jsonc").write_text(src_cfg.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            (tmp_wt / ".markdownlint-cli2.jsonc").write_text(DEFAULT_MARKDOWNLINT_CONFIG_JSON, encoding="utf-8")
        touched, sanitized = _apply_delta_to_worktree_with_stats(tmp_wt, delta)
        lint_targets = [rel for rel in touched if rel.endswith(".md") and not rel.startswith("RW/raw-evidence/")]
        linter = run_markdownlint or _default_markdownlint_runner
        lint_ok, lint_err = linter(tmp_wt, lint_targets)
        if not lint_ok:
            raise WikiValidationError(f"markdownlint-cli2 preflight failed: {lint_err[:800]}")
        return {
            "ok": True,
            "sanitized": sanitized,
            "rendered_files": touched,
            "lint_targets": lint_targets,
            "markdownlint_checked": bool(run_markdownlint is not None or find_markdownlint() is not None),
        }


def verify_wiki_worktree(
    wt: Path,
    *,
    changed_files: Sequence[str],
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    if not changed_files:
        raise WikiValidationError("No changed files produced by delta")
    for rel in changed_files:
        norm = rel.replace("\\", "/")
        if not norm.startswith("RW/") or ".." in norm.split("/"):
            raise WikiValidationError(f"Disallowed wiki path outside RW/: {rel}")

    rw_dir = wt / "RW"
    required_fm_keys = ("type", "title", "created", "updated", "status", "sources", "tags")
    lint_targets: list[str] = []

    for rel in changed_files:
        if not rel.endswith(".md"):
            continue
        if rel.startswith("RW/raw-evidence/"):
            continue
        lint_targets.append(rel)
        full = wt / rel
        if not full.exists():
            raise WikiValidationError(f"Expected changed file missing: {rel}")
        text = full.read_text(encoding="utf-8")
        parts = rel.split("/")
        if len(parts) == 3 and parts[1] in ("sources", "topics", "entities", "synthesis"):
            fm, _, _ = _split_frontmatter(text)
            for key in required_fm_keys:
                if key not in fm:
                    raise WikiValidationError(f"Missing frontmatter key {key!r} in {rel}")
        stripped = _strip_code_from_markdown(text)
        for match in WIKILINK_RE.finditer(stripped):
            target = match.group(1)
            if not _resolve_wikilink_target(wt, target):
                raise WikiValidationError(f"Broken wikilink [[{target}]] in {rel}")

    disk_counts = _count_category_pages(rw_dir)
    index_path = rw_dir / "index.md"
    sources_index_path = rw_dir / "sources-index.md"
    split_mode = sources_index_path.is_file()

    if index_path.exists():
        idx_text = index_path.read_text(encoding="utf-8")
        status_m = re.search(r"\*\*Status:\s*(\d+)\s+sources ingested\.\*\*", idx_text)
        if status_m and int(status_m.group(1)) != disk_counts["sources"]:
            raise WikiValidationError(
                f"index.md status count {status_m.group(1)} != disk {disk_counts['sources']}"
            )
        for cat, heading in CATEGORY_TO_HEADING.items():
            h_m = re.search(rf"^## {heading}\s*\((\d+)\)\s*$", idx_text, re.MULTILINE)
            if h_m and int(h_m.group(1)) != disk_counts[cat]:
                raise WikiValidationError(
                    f"index.md {heading} count {h_m.group(1)} != disk {disk_counts[cat]}"
                )

    if split_mode:
        src_idx_text = sources_index_path.read_text(encoding="utf-8")
        src_h_m = re.search(r"^## Sources\s*\((\d+)\)\s*$", src_idx_text, re.MULTILINE)
        if src_h_m is None:
            raise WikiValidationError("sources-index.md missing '## Sources (N)' heading")
        if int(src_h_m.group(1)) != disk_counts["sources"]:
            raise WikiValidationError(
                f"sources-index.md Sources count {src_h_m.group(1)} != disk {disk_counts['sources']}"
            )

    lint_res = _lint_wiki_targets_scoped(wt, lint_targets, run_markdownlint=run_markdownlint)
    if not lint_res["ok"]:
        raise WikiValidationError("markdownlint-cli2 failed: " + "\n".join(lint_res["blocking_errors"])[:800])

    return {
        "ok": True,
        "checked_files": list(changed_files),
        "lint_targets": lint_targets,
        "preexisting_lint_warnings": lint_res["preexisting_errors"],
    }


def _run_commit_cycle_in_worktree(
    wt: Path,
    cfg: WikiHubConfig,
    delta: Mapping[str, Any],
    *,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> tuple[str, list[str], list[str]]:
    del cfg
    touched = apply_delta_to_worktree(wt, delta)
    verify_res = verify_wiki_worktree(wt, changed_files=touched, run_markdownlint=run_markdownlint)

    add1 = _run_git(["add", "--", *touched], cwd=wt, timeout_s=15.0)
    if add1.returncode != 0:
        raise WikiTransientError(f"git add failed: {(add1.stderr or add1.stdout).strip()}")

    kind = _resolve_wiki_kind(delta.get("kind"))
    commit1_args = ["commit", "-m", f"docs: {kind} {delta['title']}"]
    receipt_id = str(delta.get("receipt_id") or "").strip()
    if receipt_id:
        commit1_args.extend(["-m", f"Factory-Wiki-Receipt: {receipt_id}"])
    commit1 = _run_git(commit1_args, cwd=wt, timeout_s=20.0)
    if commit1.returncode != 0:
        raise WikiTransientError(f"git commit failed: {(commit1.stderr or commit1.stdout).strip()}")

    head_proc = _run_git(["rev-parse", "HEAD"], cwd=wt, timeout_s=10.0)
    if head_proc.returncode != 0:
        raise WikiTransientError("git rev-parse HEAD failed after commit")
    return (
        head_proc.stdout.strip(),
        list(verify_res.get("preexisting_lint_warnings", [])),
        list(verify_res.get("lint_targets", [])),
    )


def _find_existing_receipt_commit(wiki_dir: Path, ref: str, receipt_id: str) -> str | None:
    rid = (receipt_id or "").strip()
    if not rid or not wiki_dir.exists():
        return None
    expected_line = f"Factory-Wiki-Receipt: {rid}"
    proc = _run_git(
        [
            "log",
            "-n",
            "100",
            "--fixed-strings",
            f"--grep={expected_line}",
            "--format=%H%x00%B%x1e",
            ref,
        ],
        cwd=wiki_dir,
        timeout_s=15.0,
    )
    if proc.returncode != 0:
        return None
    for record in proc.stdout.split("\x1e"):
        record = record.strip()
        if not record or "\x00" not in record:
            continue
        sha, body = record.split("\x00", 1)
        sha = sha.strip()
        if sha and any(line.strip() == expected_line for line in body.splitlines()):
            return sha
    return None


def _compute_retry_backoff_s(attempts: int, cfg: WikiHubConfig) -> float:
    base = max(0.0, float(cfg.retry_backoff_base_s))
    cap = max(base, float(cfg.retry_backoff_max_s))
    return min(cap, base * (2 ** max(0, int(attempts) - 1)))


def _create_temp_wiki_worktree(cfg: WikiHubConfig) -> Path:
    wiki_dir = cfg.wiki_dir
    if not wiki_dir.exists():
        raise WikiTransientError(f"wiki_dir missing: {wiki_dir}")

    fetch = _run_git(["fetch", cfg.remote, cfg.branch], cwd=wiki_dir, timeout_s=cfg.git_network_timeout_s)
    if fetch.returncode != 0:
        raise WikiTransientError(f"git fetch failed: {(fetch.stderr or fetch.stdout).strip()}")

    wt_path = Path(tempfile.mkdtemp(prefix="factory-wiki-wt-"))
    os.rmdir(wt_path)
    add_wt = _run_git(
        ["worktree", "add", "--detach", str(wt_path), f"{cfg.remote}/{cfg.branch}"],
        cwd=wiki_dir,
        timeout_s=20.0,
    )
    if add_wt.returncode != 0:
        raise WikiTransientError(f"git worktree add failed: {(add_wt.stderr or add_wt.stdout).strip()}")
    return wt_path


def _remove_temp_wiki_worktree(cfg: WikiHubConfig, wt: Path | None) -> None:
    if wt is None:
        return
    if cfg.wiki_dir.exists():
        try:
            _run_git(["worktree", "remove", "--force", str(wt)], cwd=cfg.wiki_dir, timeout_s=15.0)
        except Exception:
            pass
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    _prune_wiki_worktrees(cfg.wiki_dir)


def _acquire_writer_lock(ledger: FactoryLedger, cfg: WikiHubConfig) -> tuple[bool, str, bool]:
    holder = f"writer:{os.getpid()}"
    acquired, current = ledger.acquire_lock("wiki_writer", holder)
    if acquired:
        return True, holder, False
    info = ledger.lock_status("wiki_writer")
    if info is not None:
        age = time.time() - float(info.get("acquired_at") or 0.0)
        if age >= cfg.writer_lock_stale_s:
            ledger.release_lock("wiki_writer", str(info["holder"]))
            acquired, current = ledger.acquire_lock("wiki_writer", holder)
            if acquired:
                return True, holder, True
    return False, current, False


def _is_non_fast_forward(stderr: str) -> bool:
    low = stderr.lower()
    return "non-fast-forward" in low or "[rejected]" in low or "fetch first" in low


def _reconcile_wiki_queue_alerts(
    ledger: FactoryLedger,
    *,
    applied_item: WikiQueueRecord | None = None,
) -> int:
    open_alerts = [a for a in ledger.list_alerts(open_only=True) if a.source == "wiki_queue_failed"]
    if not open_alerts:
        return 0
    failed_items = ledger.list_wiki_queue(status="failed", limit=500)
    applied_items = ledger.list_wiki_queue(status="applied", limit=500)
    if applied_item is not None and all(r.receipt_id != applied_item.receipt_id for r in applied_items):
        applied_items.append(applied_item)

    failed_receipt_ids = {r.receipt_id for r in failed_items}
    failed_lane_ids = {r.lane_id for r in failed_items if r.lane_id}
    failed_titles = {
        t
        for r in failed_items
        for t in (f"Wiki delta failed: {r.title or r.receipt_id}", f"Wiki delta failed: {r.receipt_id}")
    }

    applied_receipt_ids = {r.receipt_id for r in applied_items}
    applied_lane_ids = {r.lane_id for r in applied_items if r.lane_id}
    applied_titles = {
        t
        for r in applied_items
        for t in (f"Wiki delta failed: {r.title or r.receipt_id}", f"Wiki delta failed: {r.receipt_id}")
    }

    resolved = 0
    for alert in open_alerts:
        matched_applied = False
        if alert.dedupe_key.startswith("wiki_queue:"):
            rid = alert.dedupe_key.removeprefix("wiki_queue:")
            matched_applied = rid in applied_receipt_ids and rid not in failed_receipt_ids
        else:
            if alert.title in applied_titles and alert.title not in failed_titles:
                matched_applied = True
            elif alert.lane_id and alert.lane_id in applied_lane_ids and alert.lane_id not in failed_lane_ids:
                matched_applied = True
        if matched_applied:
            resolved += ledger.resolve_alerts(
                alert_id=alert.alert_id,
                source="wiki_queue_failed",
                resolved_by="wiki_delta_applied",
            )
    return resolved


def process_next_wiki_delta(
    ledger: FactoryLedger,
    cfg: WikiHubConfig | None = None,
    *,
    push: bool = True,
    ignore_backoff: bool = False,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    conf = cfg or load_wiki_config()
    acquired, holder, recovered_stale = _acquire_writer_lock(ledger, conf)
    if not acquired:
        return {"ok": True, "action": "lock_busy", "holder": holder}

    item = None
    try:
        reclaimed = ledger.reclaim_stale_wiki_processing(
            stale_after_s=conf.writer_lock_stale_s,
            max_attempts=conf.max_attempts,
            force=recovered_stale,
            cooldown_s=conf.failed_transient_cooldown_s,
        )
        for rec in reclaimed:
            if rec.status == "failed":
                ledger.open_alert(
                    f"Wiki delta failed: {rec.title or rec.receipt_id}",
                    source="wiki_queue_failed",
                    lane_id=rec.lane_id or None,
                    repo=rec.repo_name or "",
                    dedupe_key=f"wiki_queue:{rec.receipt_id}",
                    body=rec.last_error,
                )
        item = ledger.claim_next_wiki_queue_item(
            allow_transient_heal=True,
            ignore_backoff=ignore_backoff,
        )
        if item is None:
            alerts_resolved = _reconcile_wiki_queue_alerts(ledger)
            return {"ok": True, "action": "idle", "alerts_resolved": alerts_resolved}

        delta = validate_wiki_delta(item.payload)
        applied_sha = ""
        already_on_remote = False
        preexisting_warnings: list[str] = []
        checked_lint_targets: list[str] = []
        max_nff_attempts = max(1, int(conf.nff_push_retries)) + 1
        ls_timeout_s = min(30.0, max(20.0, conf.git_network_timeout_s))
        for attempt in range(max_nff_attempts):
            wt: Path | None = None
            try:
                wt = _create_temp_wiki_worktree(conf)
                existing_remote_sha = _find_existing_receipt_commit(
                    conf.wiki_dir,
                    f"{conf.remote}/{conf.branch}",
                    item.receipt_id,
                )
                if existing_remote_sha:
                    applied_sha = existing_remote_sha
                    already_on_remote = True
                    break
                applied_sha, preexisting_warnings, checked_lint_targets = _run_commit_cycle_in_worktree(
                    wt,
                    conf,
                    delta,
                    run_markdownlint=run_markdownlint,
                )
                if push:
                    push_proc = _run_git(
                        ["push", conf.remote, f"HEAD:refs/heads/{conf.branch}"],
                        cwd=wt,
                        timeout_s=conf.git_network_timeout_s,
                    )
                    if push_proc.returncode != 0:
                        err_text = (push_proc.stderr or push_proc.stdout).strip()
                        if push_proc.returncode == 124 or "timed out" in err_text.lower():
                            verify_ls = _run_git(
                                ["ls-remote", conf.remote, f"refs/heads/{conf.branch}"],
                                cwd=wt,
                                timeout_s=ls_timeout_s,
                            )
                            if (
                                verify_ls.returncode == 0
                                and verify_ls.stdout.strip()
                                and verify_ls.stdout.strip().split()[0] == applied_sha
                            ):
                                break
                        if attempt < (max_nff_attempts - 1) and _is_non_fast_forward(err_text):
                            continue
                        raise WikiTransientError(f"git push failed: {err_text}")

                    ls_proc = _run_git(
                        ["ls-remote", conf.remote, f"refs/heads/{conf.branch}"],
                        cwd=wt,
                        timeout_s=ls_timeout_s,
                    )
                    if ls_proc.returncode != 0 or not ls_proc.stdout.strip():
                        raise WikiTransientError("git ls-remote verification failed")
                    remote_sha = ls_proc.stdout.strip().split()[0]
                    if remote_sha != applied_sha:
                        raise WikiTransientError(
                            f"ls-remote SHA mismatch: expected {applied_sha}, got {remote_sha}"
                        )
                break
            finally:
                _remove_temp_wiki_worktree(conf, wt)

        sync_res = ensure_wiki_hub_synced(conf)
        completed = ledger.complete_wiki_queue_item(item.receipt_id, applied_sha=applied_sha)
        alerts_resolved = _reconcile_wiki_queue_alerts(ledger, applied_item=completed or item)
        if preexisting_warnings:
            ledger.open_alert(
                "Wiki hub has pre-existing markdownlint issues",
                source="wiki_hub_lint",
                lane_id=None,
                dedupe_key=WIKI_HUB_LINT_DEDUPE_KEY,
                body="\n".join(preexisting_warnings)[:800],
            )
        else:
            for alert in ledger.list_alerts(open_only=True):
                if alert.source != "wiki_hub_lint" or alert.dedupe_key != WIKI_HUB_LINT_DEDUPE_KEY:
                    continue
                parsed_alert_diags, _ = _parse_markdownlint_diagnostics(alert.body or "")
                alert_paths = {rel_path for rel_path, _, _ in parsed_alert_diags}
                if alert_paths and alert_paths.issubset(set(checked_lint_targets)):
                    ledger.resolve_alerts(
                        dedupe_key=WIKI_HUB_LINT_DEDUPE_KEY,
                        source="wiki_hub_lint",
                        resolved_by="wiki_hub_lint_clean",
                    )
                    break
        ledger.record_event(
            "wiki_delta_applied",
            {
                "receipt_id": item.receipt_id,
                "applied_sha": applied_sha,
                "title": item.title,
                "hub_sync": sync_res.get("action"),
                "alerts_resolved": alerts_resolved,
                "preexisting_lint_count": len(preexisting_warnings),
                "already_on_remote": already_on_remote,
            },
            lane_id=item.lane_id or None,
        )
        return {
            "ok": True,
            "action": "applied",
            "receipt_id": item.receipt_id,
            "applied_sha": applied_sha,
            "already_on_remote": already_on_remote,
            "hub_sync": sync_res,
            "alerts_resolved": alerts_resolved,
            "preexisting_lint_warnings": preexisting_warnings,
        }
    except WikiValidationError as exc:
        err = str(exc)
        if item is not None:
            updated = ledger.fail_wiki_queue_item(
                item.receipt_id,
                err,
                retryable=False,
                max_attempts=conf.max_attempts,
                error_kind="validation",
            )
            ledger.record_event(
                "wiki_delta_failed",
                {
                    "receipt_id": item.receipt_id,
                    "error": err,
                    "retryable": False,
                    "error_kind": "validation",
                },
                lane_id=item.lane_id or None,
            )
            if updated is not None and updated.status == "failed":
                ledger.open_alert(
                    f"Wiki delta failed: {item.title or item.receipt_id}",
                    source="wiki_queue_failed",
                    lane_id=item.lane_id or None,
                    repo=item.repo_name or "",
                    dedupe_key=f"wiki_queue:{item.receipt_id}",
                    body=err,
                )
        return {
            "ok": False,
            "action": "failed",
            "receipt_id": item.receipt_id if item else None,
            "error": err,
            "retryable": False,
            "error_kind": "validation",
        }
    except Exception as exc:
        err = str(exc)
        retryable = isinstance(exc, (WikiTransientError, subprocess.TimeoutExpired, OSError))
        error_kind = "transient" if retryable else "validation"
        next_retry_at: float | None = None
        if item is not None:
            backoff_s = _compute_retry_backoff_s(item.attempts, conf) if retryable else 0.0
            updated = ledger.fail_wiki_queue_item(
                item.receipt_id,
                err,
                retryable=retryable,
                max_attempts=conf.max_attempts,
                backoff_s=backoff_s,
                cooldown_s=conf.failed_transient_cooldown_s if retryable else 0.0,
                error_kind=error_kind,
            )
            next_retry_at = updated.next_retry_at if updated is not None else None
            ledger.record_event(
                "wiki_delta_failed",
                {
                    "receipt_id": item.receipt_id,
                    "error": err,
                    "retryable": retryable,
                    "error_kind": error_kind,
                    "attempts": updated.attempts if updated is not None else item.attempts,
                    "next_retry_at": next_retry_at,
                },
                lane_id=item.lane_id or None,
            )
            if updated is not None and updated.status == "failed":
                alert_body = err
                if retryable and conf.failed_transient_cooldown_s > 0:
                    alert_body = (
                        f"{err}\n\n"
                        f"(Transient git/network error after {updated.attempts} attempt(s); "
                        f"auto-retrying every {int(conf.failed_transient_cooldown_s)}s until remote recovers.)"
                    )
                ledger.open_alert(
                    f"Wiki delta failed: {item.title or item.receipt_id}",
                    source="wiki_queue_failed",
                    lane_id=item.lane_id or None,
                    repo=item.repo_name or "",
                    dedupe_key=f"wiki_queue:{item.receipt_id}",
                    body=alert_body,
                )
        return {
            "ok": False,
            "action": "failed",
            "receipt_id": item.receipt_id if item else None,
            "error": err,
            "retryable": retryable,
            "error_kind": error_kind,
            "next_retry_at": next_retry_at,
        }
    finally:
        ledger.release_lock("wiki_writer", holder)


def enqueue_wiki_delta_receipt(
    ledger: FactoryLedger,
    delta: Mapping[str, Any],
    *,
    status: str = "pending",
    replace: bool = False,
) -> tuple[WikiQueueRecord, bool, bool]:
    try:
        rec, created = ledger.enqueue_wiki_delta(
            str(delta["receipt_id"]),
            delta,
            lane_id=str(delta.get("lane_id") or ""),
            source_machine=str(delta.get("source_machine") or ""),
            repo_name=str(delta.get("repo_name") or ""),
            commit_sha=str(delta.get("commit_sha") or ""),
            title=str(delta.get("title") or ""),
            status=status,
            replace=replace,
        )
    except ValueError as exc:
        raise WikiValidationError(str(exc)) from exc
    return rec, created, bool(replace and not created)


def drop_wiki_queue_item(
    ledger: FactoryLedger,
    receipt_id: str,
) -> dict[str, Any]:
    rid = str(receipt_id or "").strip()
    if not rid:
        raise WikiValidationError("receipt_id must be non-empty")
    try:
        deleted = ledger.delete_wiki_queue_item(rid)
    except ValueError as exc:
        raise WikiValidationError(str(exc)) from exc
    if deleted is None:
        raise WikiValidationError(f"Unknown receipt_id: {rid}")

    open_alerts = [a for a in ledger.list_alerts(open_only=True) if a.source == "wiki_queue_failed"]
    remaining_failed = ledger.list_wiki_queue(status="failed", limit=500)
    remaining_titles = {
        t
        for r in remaining_failed
        for t in (f"Wiki delta failed: {r.title or r.receipt_id}", f"Wiki delta failed: {r.receipt_id}")
    }
    deleted_titles = {
        f"Wiki delta failed: {deleted.title or deleted.receipt_id}",
        f"Wiki delta failed: {deleted.receipt_id}",
    }
    alerts_resolved = 0
    for alert in open_alerts:
        matched = False
        if alert.dedupe_key == f"wiki_queue:{rid}":
            matched = True
        elif not alert.dedupe_key and alert.title in deleted_titles and alert.title not in remaining_titles:
            matched = True
        if matched:
            alerts_resolved += ledger.resolve_alerts(
                alert_id=alert.alert_id,
                source="wiki_queue_failed",
                resolved_by="wiki_delta_dropped",
            )

    ledger.record_event(
        "wiki_delta_dropped",
        {
            "receipt_id": deleted.receipt_id,
            "previous_status": deleted.status,
            "title": deleted.title,
            "alerts_resolved": alerts_resolved,
        },
        lane_id=deleted.lane_id or None,
    )
    return {
        "ok": True,
        "dropped": True,
        "receipt_id": deleted.receipt_id,
        "previous_status": deleted.status,
        "alerts_resolved": alerts_resolved,
        "item": deleted.to_dict(),
    }


def drain_wiki_queue(
    ledger: FactoryLedger,
    cfg: WikiHubConfig | None = None,
    *,
    max_items: int = 20,
    push: bool = True,
    ignore_backoff: bool = False,
    run_markdownlint: Callable[[Path, Sequence[str]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    conf = cfg or load_wiki_config()
    processed: list[dict[str, Any]] = []
    for _ in range(max(1, int(max_items))):
        res = process_next_wiki_delta(
            ledger,
            conf,
            push=push,
            ignore_backoff=ignore_backoff,
            run_markdownlint=run_markdownlint,
        )
        if res.get("action") in ("idle", "lock_busy"):
            break
        processed.append(res)
        if not res.get("ok") and res.get("retryable"):
            break
    return {
        "ok": all(r.get("ok") for r in processed),
        "processed_count": len(processed),
        "results": processed,
        "summary": ledger.wiki_queue_summary(),
    }
