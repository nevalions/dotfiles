"""Thinker M2M multi-stage organizer, Jev Gate 1/2 router, AGY analyzer, and Bead executor."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse

from .artifacts import _cleanup_audit_env
from .beads import discover_local_bead_repos, file_bead, list_open_beads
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


@dataclass(frozen=True)
class ThinkerWatchConfig:
    enabled: bool = False
    paused: bool = False
    base_url: str = DEFAULT_THINKER_BASE_URL
    worker_id: str = ""
    poll_interval_s: float = 60.0
    lease_seconds: int = 300
    max_organize: int = 5
    max_analyze: int = 3
    max_bead_actions: int = 5
    retry_delay_seconds: int = 60
    use_flash: bool = True
    use_jev: bool = True
    stage1_agy_model: str = MODEL_BRAIN_FAST
    stage1_timeout_s: float = 90.0
    stage2_timeout_s: float = 180.0
    auto_spawn_label: str = "auto-factory"
    sync_dolt: bool = True
    wiki_dir: str = ""
    max_local_candidates: int = 12
    max_thinker_candidates: int = 16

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
        lease_seconds=_clamp_int(raw.get("lease_seconds"), 300, 30, 3600),
        max_organize=_clamp_int(raw.get("max_organize"), 5, 0, 50),
        max_analyze=_clamp_int(raw.get("max_analyze"), 3, 0, 50),
        max_bead_actions=_clamp_int(raw.get("max_bead_actions"), 5, 0, 50),
        retry_delay_seconds=_clamp_int(raw.get("retry_delay_seconds"), 60, 5, 86400),
        use_flash=bool(raw.get("use_flash", True)),
        use_jev=bool(raw.get("use_jev", True)),
        stage1_agy_model=stage1_model,
        stage1_timeout_s=_clamp_float(raw.get("stage1_timeout_s"), 90.0, 10.0, 600.0),
        stage2_timeout_s=_clamp_float(raw.get("stage2_timeout_s"), 180.0, 10.0, 900.0),
        auto_spawn_label=auto_label,
        sync_dolt=bool(raw.get("sync_dolt", True)),
        wiki_dir=str(raw.get("wiki_dir") or "").strip(),
        max_local_candidates=_clamp_int(raw.get("max_local_candidates"), 12, 0, 50),
        max_thinker_candidates=_clamp_int(raw.get("max_thinker_candidates"), 16, 0, 50),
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

    def _sanitize_error(self, text: str) -> str:
        msg = str(text or "")
        if self._token:
            msg = msg.replace(self._token, "[REDACTED]")
        return msg[:1000]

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
                "deny": ["write_file(*)", "command(*)"],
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
            "deny": ["write_file(*)", "command(*)"],
            "allow": allow,
        }
    }
    if trusted:
        doc["trustedWorkspaces"] = trusted
    return json.dumps(doc, ensure_ascii=False, sort_keys=True)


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
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", f"agy timed out after {timeout_s}s"
    except FileNotFoundError as exc:
        return 127, "", f"agy executable not found: {exc}"
    except OSError as exc:
        return 126, "", f"agy failed to start: {exc}"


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
) -> str:
    payload = {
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
    return (
        "Read-only analysis task. Do NOT edit files or run shell commands. Never read any `RO/` directory. "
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
        wiki_dir: str | Path | None = None,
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
        self._list_open_beads = list_open_beads_fn or list_open_beads
        self._discover_repos = discover_repos_fn or discover_local_bead_repos
        self._file_bead = file_bead_fn or file_bead
        self._explicit_wiki_dir = Path(wiki_dir).expanduser() if wiki_dir is not None else None
        self._env = env
        self._env_path = env_path
        self.now_fn = now_fn or time.time
        self._last_poll_at: float = 0.0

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

    def _process_analyze_item(
        self,
        bundle: Mapping[str, Any],
        *,
        client: ThinkerApiClient,
        cfg: ThinkerWatchConfig,
        worker_id: str,
        repos: Sequence[Path],
        wiki_dir: Path | None,
    ) -> dict[str, Any]:
        thought = bundle.get("thought") if isinstance(bundle.get("thought"), Mapping) else {}
        thought_id = str(thought.get("id") or "").strip()
        item_key = f"thought:{thought_id}"
        now = float(self.now_fn())
        raw_tier = str(thought.get("stage2_model_tier") or MODEL_BRAIN_STANDARD).strip()
        model_tier = raw_tier if raw_tier in VALID_STAGE2_MODEL_TIERS else MODEL_BRAIN_STANDARD

        self.ledger.upsert_thinker_watch_item(
            item_key,
            item_type="thought",
            thought_id=thought_id,
            stage="analyzing",
            status="in_progress",
            stage2_model_tier=model_tier,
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

        repo_map = {p.name: p for p in repos}
        resolved_repo_name = str(thought.get("resolved_repo") or "").strip()
        resolved_repo_path = repo_map.get(resolved_repo_name)
        settings_json = _build_stage2_settings(wiki_dir=wiki_dir, resolved_repo_path=resolved_repo_path)
        prompt = _stage2_prompt(
            thought,
            merged_cands,
            wiki_dir=wiki_dir,
            resolved_repo_path=resolved_repo_path,
        )

        rc, stdout, stderr = self._run_agy(
            prompt,
            model=model_tier,
            settings_json=settings_json,
            timeout_s=cfg.stage2_timeout_s,
            cwd=resolved_repo_path,
        )
        parsed_stream = _parse_agy_output(stdout) if stdout.strip() else {"text": "", "model": "", "usage": None, "api_calls": 0, "conversation_id": ""}
        resp_model = str(parsed_stream["model"])
        self._record_agy_token_usage(
            scope="stage2_analyze",
            role="thinker_stage2",
            model=resp_model or model_tier,
            thought_id=thought_id,
            parsed_stream=parsed_stream,
        )
        if rc != 0:
            err = f"agy_rc_{rc}:{stderr.strip()[:400]}"
            client.report_fail(
                thought_id,
                worker_id=worker_id,
                stage="analyzing",
                error=err,
                retryable=True,
                retry_delay_seconds=cfg.retry_delay_seconds,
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
        stage2 = _coerce_stage2(parsed, model_used=resp_model or model_tier) if parsed is not None else None
        if stage2 is None:
            err = "stage2_invalid_json"
            client.report_fail(
                thought_id,
                worker_id=worker_id,
                stage="analyzing",
                error=err,
                retryable=True,
                retry_delay_seconds=cfg.retry_delay_seconds,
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
        self.ledger.mark_thinker_watch_completed(
            item_key,
            stage="completed",
            outcome_status=outcome_status,
            resolved_repo=resolved_repo_name,
            now=now,
            meta_update={"stage2_model": stage2.get("model_used", ""), "model_tier": model_tier},
        )
        return {
            "thought_id": thought_id,
            "ok": True,
            "outcome_status": outcome_status,
            "model_tier": model_tier,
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
        if existing is not None and existing.bead_id and existing.status in ("completed", "bead_created"):
            resolved_repo = existing.resolved_repo or repo_name
            client.complete_bead_action(
                action_id,
                worker_id=worker_id,
                success=True,
                bead_id=existing.bead_id,
                repo=resolved_repo,
            )
            if existing.status != "completed":
                self.ledger.mark_thinker_watch_completed(
                    item_key,
                    stage="completed",
                    outcome_status="promoted_bead",
                    resolved_repo=resolved_repo,
                    bead_id=existing.bead_id,
                    now=now,
                )
            return {
                "action_id": action_id,
                "ok": True,
                "bead_id": existing.bead_id,
                "repo": resolved_repo,
                "idempotent": True,
            }

        repo_map = {p.name: p for p in repos}
        repo_path = repo_map.get(repo_name)
        if repo_path is None:
            err = f"unknown_or_unavailable_repo:{repo_name}"
            client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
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
            )
            return {"action_id": action_id, "ok": False, "error": err}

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
            client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="bead_action",
                increment_attempts=False,
                now=now,
            )
            return {"action_id": action_id, "ok": False, "error": err}

        bead_id = str(res.get("issue_id") or res.get("bead_id") or res.get("id") or "").strip()
        if not bead_id or res.get("ok") is False:
            err = str(res.get("error") or "file_bead_missing_id")
            client.complete_bead_action(action_id, worker_id=worker_id, success=False, error=err)
            self.ledger.mark_thinker_watch_failed(
                item_key,
                error=err,
                stage="bead_action",
                increment_attempts=False,
                now=now,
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
        client.complete_bead_action(
            action_id,
            worker_id=worker_id,
            success=True,
            bead_id=bead_id,
            repo=repo_path.name,
        )
        self.ledger.mark_thinker_watch_completed(
            item_key,
            stage="completed",
            outcome_status="promoted_bead",
            resolved_repo=repo_path.name,
            bead_id=bead_id,
            now=now,
            meta_update={"mode": mode, "labels": list(labels)},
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
        try:
            batch = client.claim(
                worker_id=worker_id,
                max_organize=cfg.max_organize,
                max_analyze=cfg.max_analyze,
                max_bead_actions=cfg.max_bead_actions,
                lease_seconds=cfg.lease_seconds,
            )
        except ThinkerApiError as exc:
            return {"ok": False, "skipped": False, "dry_run": False, "ts": now, "error": str(exc)}

        organize_batch = list(batch.get("organize_batch") or [])
        analyze_batch = list(batch.get("analyze_batch") or [])
        bead_actions = list(batch.get("bead_actions") or [])
        repos = self._safe_discover_repos() if (organize_batch or analyze_batch or bead_actions) else []
        wiki_dir = self._resolve_wiki_dir(cfg) if (organize_batch or analyze_batch) else None

        organized: list[dict[str, Any]] = []
        analyzed: list[dict[str, Any]] = []
        beads_executed: list[dict[str, Any]] = []
        errors: list[str] = []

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
                    wiki_dir=wiki_dir,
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
                    wiki_dir=wiki_dir,
                )
                analyzed.append(res)
                if not res.get("ok"):
                    errors.append(str(res.get("error") or "stage2_failed"))
            except Exception as exc:
                errors.append(f"analyze_error:{type(exc).__name__}:{exc}")

        for action in bead_actions:
            if not isinstance(action, Mapping) or not str(action.get("id") or "").strip():
                continue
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

        return {
            "ok": len(errors) == 0,
            "skipped": False,
            "dry_run": False,
            "ts": now,
            "worker_id": worker_id,
            "organized": organized,
            "analyzed": analyzed,
            "bead_actions": beads_executed,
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
        env=env,
        env_path=env_path,
        now_fn=now_fn,
    )
    return watcher.tick(cfg_override=cfg_override, force=force, dry_run=dry_run)
