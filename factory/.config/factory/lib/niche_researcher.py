"""Workday Agent Factory Super Crawler & Pre-Public Niche Researcher (Gemini Neon XHigh).

100% stdlib implementation integrating with `niche-finder` over strict Bearer M2M
(`/api/m2m/research/{claim,progress,complete,fail}`), `factory-api.service` wake pings
(`POST /api/niche/research`), `schedules.py` 5-field IANA-timezone cron (`0 6 * * *`
`Europe/Moscow`), and isolated headless `agy --no-server --print --output-format stream-json`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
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
import urllib.request
import xml.etree.ElementTree as ET

from .artifacts import _cleanup_audit_env, prepare_isolated_agy_home
from .jev_questions import DEFAULT_CONFIG_DIR, agy_model_args, read_secure_env_key
from .ledger import FactoryLedger
from .llm_router import request_bytes_with_socks_fallback, request_json_with_socks_fallback
from .schedules import (
    DEFAULT_MAX_LOOKBACK_HOURS,
    format_iso_utc,
    format_local_datetime,
    format_slot_key,
    latest_due_slot,
    next_fire_time,
    parse_cron,
    resolve_timezone,
)
from .telemetry import parse_agy_stream_json

DEFAULT_NICHE_BASE_URL = "https://niches.butakov.su"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "niche-researcher.json"
DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory"
DEFAULT_WAKE_PATH = DEFAULT_STATE_DIR / "niche-research-wake.json"
DEFAULT_STATE_PATH = DEFAULT_STATE_DIR / "niche-researcher-state.json"

ENV_CONFIG_PATH = "FACTORY_NICHE_RESEARCHER_CONFIG"
ENV_PAUSED = "FACTORY_NICHE_RESEARCHER_PAUSED"
ENV_BASE_URL = "NICHE_FINDER_BASE_URL"
ENV_API_TOKEN = "NICHE_FINDER_API_TOKEN"
ENV_WAKE_PATH = "FACTORY_NICHE_RESEARCH_WAKE_PATH"

DEFAULT_TRIAGE_MODEL = "gemini-helium-medium"
DEFAULT_SYNTHESIS_MODEL = "gemini-4-neon-xhigh"
DEFAULT_SCHEDULE_CRON = "0 6 * * *"
DEFAULT_SCHEDULE_TZ = "Europe/Moscow"

MAX_CRAWL_BYTES = 2 * 1024 * 1024
USER_AGENT = "niche-finder-factory/0.2 (+https://niches.butakov.su)"
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_REGION_RE = re.compile(r"^[A-Z]{2,8}$")
_COMPACT_NUM_RE = re.compile(r"^([0-9]+(?:[.,][0-9]+)?)\s*([KMBkmb])?$")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")

# Pure-reasoning AGY settings JSON: disables tools/MCP so headless Neon/Helium stays fast & safe
_PURE_REASONING_AGY_SETTINGS = json.dumps(
    {
        "permissions": {
            "deny": [
                "Bash(*)",
                "Edit(*)",
                "Write(*)",
                "Read(*)",
                "WebFetch(*)",
                "mcp(*)",
            ]
        }
    },
    separators=(",", ":"),
)


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if val in _TRUTHY:
        return True
    if val in _FALSY:
        return False
    return None


def _normalize_region(raw: str | None, *, fallback: str = "RU") -> str:
    code = str(raw or "").strip().upper()
    if _REGION_RE.fullmatch(code):
        return code
    return fallback


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int | None = None) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def default_niche_researcher_config_path(env: Mapping[str, str] | None = None) -> Path:
    active = os.environ if env is None else env
    override = str(active.get(ENV_CONFIG_PATH) or "").strip()
    if override:
        return Path(override).expanduser()
    xdg = str(active.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "niche-researcher.json"


def default_niche_research_wake_path(env: Mapping[str, str] | None = None) -> Path:
    active = os.environ if env is None else env
    override = str(active.get(ENV_WAKE_PATH) or "").strip()
    if override:
        return Path(override).expanduser()
    xdg = str(active.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "factory" / "niche-research-wake.json"


def default_niche_researcher_state_path(env: Mapping[str, str] | None = None) -> Path:
    active = os.environ if env is None else env
    xdg = str(active.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "factory" / "niche-researcher-state.json"


def write_research_wake_marker(
    payload: Mapping[str, Any],
    *,
    wake_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Atomically write an on-demand wake signal for `factory-watch.service`."""
    target = Path(wake_path).expanduser() if wake_path is not None else default_niche_research_wake_path(env)
    record = {
        "job_id": str(payload.get("job_id") or "").strip(),
        "region_code": _normalize_region(str(payload.get("region_code") or ""), fallback="RU"),
        "focus_topic": str(payload.get("focus_topic") or "").strip()[:300],
        "requested_by": str(payload.get("requested_by") or "api").strip()[:120],
        "requested_at": format_iso_utc(time.time()),
    }
    return _atomic_write_json(target, record, mode=0o600)


def has_research_wake_marker(
    *,
    wake_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    target = Path(wake_path).expanduser() if wake_path is not None else default_niche_research_wake_path(env)
    return target.is_file()


def consume_research_wake_marker(
    *,
    wake_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Read and remove the wake marker if present."""
    target = Path(wake_path).expanduser() if wake_path is not None else default_niche_research_wake_path(env)
    if not target.is_file():
        return None
    data: dict[str, Any] | None = None
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
    return data


def load_niche_api_token(
    *,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
) -> str:
    """Load Bearer `NICHE_FINDER_API_TOKEN` from env or `0600 ~/.config/factory/.env`."""
    if env is not None:
        tok = str(env.get(ENV_API_TOKEN) or "").strip()
        if tok:
            return tok
    else:
        tok = str(os.environ.get(ENV_API_TOKEN) or "").strip()
        if tok:
            return tok
    return read_secure_env_key(ENV_API_TOKEN, env_path=env_path).strip()


@dataclass(frozen=True)
class NicheResearcherConfig:
    """Persistent configuration for the Factory Super Crawler & Neon XHigh Researcher."""

    enabled: bool = False
    paused: bool = False
    base_url: str = DEFAULT_NICHE_BASE_URL
    worker_id: str = ""
    poll_interval_s: float = 45.0
    lease_seconds: int = 900
    schedule_cron: str = DEFAULT_SCHEDULE_CRON
    schedule_tz: str = DEFAULT_SCHEDULE_TZ
    allow_scheduled_run: bool = True
    default_region: str = "RU"
    crawler_triage_model: str = DEFAULT_TRIAGE_MODEL
    synthesis_model: str = DEFAULT_SYNTHESIS_MODEL
    use_helium_triage: bool = True
    triage_timeout_s: float = 120.0
    synthesis_timeout_s: float = 480.0
    crawler_timeout_s: float = 15.0
    max_opportunities: int = 5
    wake_file: str = ""
    state_file: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "paused": bool(self.paused),
            "base_url": str(self.base_url).rstrip("/"),
            "worker_id": str(self.worker_id),
            "poll_interval_s": float(self.poll_interval_s),
            "lease_seconds": int(self.lease_seconds),
            "schedule_cron": str(self.schedule_cron),
            "schedule_tz": str(self.schedule_tz),
            "allow_scheduled_run": bool(self.allow_scheduled_run),
            "default_region": _normalize_region(self.default_region),
            "crawler_triage_model": str(self.crawler_triage_model),
            "synthesis_model": str(self.synthesis_model),
            "use_helium_triage": bool(self.use_helium_triage),
            "triage_timeout_s": float(self.triage_timeout_s),
            "synthesis_timeout_s": float(self.synthesis_timeout_s),
            "crawler_timeout_s": float(self.crawler_timeout_s),
            "max_opportunities": max(1, min(int(self.max_opportunities), 15)),
            "wake_file": str(self.wake_file),
            "state_file": str(self.state_file),
        }


def load_niche_researcher_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> NicheResearcherConfig:
    """Load `niche-researcher.json` with safe defaults and env overrides."""
    path = (
        Path(config_path).expanduser()
        if config_path is not None
        else default_niche_researcher_config_path(env)
    )
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}

    active_env = os.environ if env is None else env
    base_url = str(active_env.get(ENV_BASE_URL) or data.get("base_url") or DEFAULT_NICHE_BASE_URL).strip().rstrip("/")
    paused_env = _parse_bool_env(active_env.get(ENV_PAUSED))
    paused = bool(data.get("paused", False)) if paused_env is None else paused_env

    cron_raw = str(data.get("schedule_cron") or DEFAULT_SCHEDULE_CRON).strip()
    try:
        parse_cron(cron_raw)
    except ValueError:
        cron_raw = DEFAULT_SCHEDULE_CRON

    return NicheResearcherConfig(
        enabled=bool(data.get("enabled", False)),
        paused=paused,
        base_url=base_url or DEFAULT_NICHE_BASE_URL,
        worker_id=str(data.get("worker_id") or "").strip(),
        poll_interval_s=max(5.0, float(data.get("poll_interval_s", 45.0))),
        lease_seconds=max(120, min(3600, int(data.get("lease_seconds", 900)))),
        schedule_cron=cron_raw,
        schedule_tz=str(data.get("schedule_tz") or DEFAULT_SCHEDULE_TZ).strip() or DEFAULT_SCHEDULE_TZ,
        allow_scheduled_run=bool(data.get("allow_scheduled_run", True)),
        default_region=_normalize_region(str(data.get("default_region") or "RU")),
        crawler_triage_model=str(data.get("crawler_triage_model") or DEFAULT_TRIAGE_MODEL).strip(),
        synthesis_model=str(data.get("synthesis_model") or DEFAULT_SYNTHESIS_MODEL).strip(),
        use_helium_triage=bool(data.get("use_helium_triage", True)),
        triage_timeout_s=max(30.0, float(data.get("triage_timeout_s", 120.0))),
        synthesis_timeout_s=max(60.0, float(data.get("synthesis_timeout_s", 480.0))),
        crawler_timeout_s=max(5.0, float(data.get("crawler_timeout_s", 15.0))),
        max_opportunities=max(1, min(15, int(data.get("max_opportunities", 5)))),
        wake_file=str(data.get("wake_file") or "").strip(),
        state_file=str(data.get("state_file") or "").strip(),
    )


def save_niche_researcher_config(
    cfg: NicheResearcherConfig,
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    path = (
        Path(config_path).expanduser()
        if config_path is not None
        else default_niche_researcher_config_path(env)
    )
    return _atomic_write_json(path, cfg.to_dict(), mode=0o600)


class NicheApiError(RuntimeError):
    """Error communicating with Niche Finder M2M API."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class NicheFinderApiClient:
    """Strict Bearer M2M client for `https://niches.butakov.su/api/m2m/*`."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_s: float = 20.0,
        transport: Callable[[str, str, Mapping[str, str], bytes | None, float], Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token.strip()
        self.timeout_s = float(timeout_s)
        self._transport = transport

    def _sanitize(self, text: str) -> str:
        out = str(text or "")
        if self._token:
            out = out.replace(self._token, "[REDACTED]")
        return out[:500]

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> Any:
        if not self._token:
            raise NicheApiError("NICHE_FINDER_API_TOKEN is not configured")
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        body_bytes: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            if self._transport is not None:
                return self._transport(method, url, headers, body_bytes, self.timeout_s)
            return request_json_with_socks_fallback(
                method,
                url,
                headers,
                body_bytes,
                self.timeout_s,
                response_label="Niche Finder API",
                require_dict=False,
            )
        except NicheApiError:
            raise
        except urllib.error.HTTPError as exc:
            raw = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            try:
                exc.close()
            except Exception:
                pass
            raise NicheApiError(
                f"Niche Finder {method} {path} HTTP {exc.code}: {self._sanitize(raw)}",
                status_code=exc.code,
            ) from None
        except Exception as exc:
            raise NicheApiError(
                f"Niche Finder {method} {path} failed ({type(exc).__name__}): {self._sanitize(str(exc))}"
            ) from None

    def get_status(self) -> dict[str, Any]:
        res = self._request("GET", "/api/m2m/status")
        return dict(res) if isinstance(res, Mapping) else {}

    def create_job(
        self,
        *,
        region_code: str | None = None,
        focus_topic: str = "",
        max_opportunities: int | None = None,
        model_tier: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": "deep_neon",
            "focus_topic": focus_topic.strip(),
        }
        if region_code:
            payload["region_code"] = _normalize_region(region_code)
        if max_opportunities is not None:
            payload["max_opportunities"] = max(1, min(15, int(max_opportunities)))
        if model_tier:
            payload["model_tier"] = model_tier.strip()
        res = self._request("POST", "/api/m2m/research/jobs", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def claim_job(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 900,
        create_scheduled_if_idle: bool = False,
        region_code: str | None = None,
        focus_topic: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "worker_id": worker_id,
            "lease_seconds": lease_seconds,
            "create_scheduled_if_idle": bool(create_scheduled_if_idle),
            "focus_topic": focus_topic.strip(),
        }
        if region_code:
            payload["region_code"] = _normalize_region(region_code)
        res = self._request("POST", "/api/m2m/research/claim", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def report_progress(
        self,
        job_id: str,
        *,
        worker_id: str,
        status: str,
        progress_pct: int,
        progress_message: str,
        stage_detail: Mapping[str, Any] | None = None,
        lease_seconds: int = 900,
    ) -> dict[str, Any]:
        jid = urllib.parse.quote(str(job_id), safe="")
        payload = {
            "worker_id": worker_id,
            "status": status,
            "progress_pct": max(0, min(100, int(progress_pct))),
            "progress_message": progress_message[:500],
            "stage_detail": dict(stage_detail or {}),
            "lease_seconds": lease_seconds,
        }
        res = self._request("POST", f"/api/m2m/research/{jid}/progress", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def complete_job(
        self,
        job_id: str,
        *,
        worker_id: str,
        signals: Sequence[Mapping[str, Any]],
        keywords: Sequence[Mapping[str, Any]],
        competitors: Sequence[Mapping[str, Any]],
        opportunities: Sequence[Mapping[str, Any]],
        result_summary: str,
        model_used: str,
        telemetry: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        jid = urllib.parse.quote(str(job_id), safe="")
        payload = {
            "worker_id": worker_id,
            "signals": [dict(s) for s in signals],
            "keywords": [dict(k) for k in keywords],
            "competitors": [dict(c) for c in competitors],
            "opportunities": [dict(o) for o in opportunities],
            "result_summary": result_summary[:2000],
            "model_used": model_used[:120],
            "telemetry": dict(telemetry or {}),
        }
        res = self._request("POST", f"/api/m2m/research/{jid}/complete", payload)
        return dict(res) if isinstance(res, Mapping) else {}

    def fail_job(self, job_id: str, *, worker_id: str, error_message: str) -> dict[str, Any]:
        jid = urllib.parse.quote(str(job_id), safe="")
        payload = {
            "worker_id": worker_id,
            "error_message": self._sanitize(error_message)[:1000] or "unknown_error",
        }
        res = self._request("POST", f"/api/m2m/research/{jid}/fail", payload)
        return dict(res) if isinstance(res, Mapping) else {}


# ---------------------------------------------------------------------------
# Stage A: Multi-Source Regional Super Crawler (Zero API Keys, Real Signals)
# ---------------------------------------------------------------------------


def _parse_compact_count(raw: str) -> int:
    m = _COMPACT_NUM_RE.match(str(raw or "").strip())
    if not m:
        return 0
    num = float(m.group(1).replace(",", "."))
    suffix = (m.group(2) or "").upper()
    if suffix == "K":
        num *= 1_000
    elif suffix == "M":
        num *= 1_000_000
    elif suffix == "B":
        num *= 1_000_000_000
    return int(num)


def _strip_html(raw: str) -> str:
    return " ".join(_TAG_STRIP_RE.sub(" ", str(raw or "")).split())


class _TelegramPreviewParser(HTMLParser):
    """Extract public message snippets, URLs, and view counts from `t.me/s/<channel>`."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[dict[str, Any]] = []
        self._in_msg = False
        self._in_text = False
        self._in_views = False
        self._cur_url = ""
        self._cur_text: list[str] = []
        self._cur_views: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = str(attr_map.get("class") or "")
        if tag == "div" and "tgme_widget_message_bubble" in cls:
            self._in_msg = True
            self._cur_url = ""
            self._cur_text = []
            self._cur_views = []
        elif self._in_msg and tag == "div" and "tgme_widget_message_text" in cls:
            self._in_text = True
        elif self._in_msg and tag == "span" and "tgme_widget_message_views" in cls:
            self._in_views = True
        elif self._in_msg and tag == "a" and "tgme_widget_message_date" in cls:
            href = str(attr_map.get("href") or "").strip()
            if href.startswith("https://t.me/"):
                self._cur_url = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._in_text:
            self._in_text = False
        elif tag == "span" and self._in_views:
            self._in_views = False
        elif tag == "div" and self._in_msg and self._cur_text and self._cur_url:
            text = " ".join("".join(self._cur_text).split())
            if len(text) >= 24:
                self.messages.append(
                    {
                        "url": self._cur_url,
                        "text": text[:600],
                        "views": _parse_compact_count("".join(self._cur_views)),
                    }
                )
            self._in_msg = False

    def handle_data(self, data: str) -> None:
        if self._in_text:
            self._cur_text.append(data)
        elif self._in_views:
            self._cur_views.append(data)


def _default_http_get(url: str, *, timeout_s: float = 15.0) -> bytes:
    return request_bytes_with_socks_fallback(
        "GET",
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, application/xml, text/html;q=0.8, */*;q=0.5",
        },
        timeout=timeout_s,
        max_bytes=MAX_CRAWL_BYTES,
    )


MAX_CRAWL_ERROR_ENTRIES = 20
MAX_CRAWL_ERROR_LEN = 300
MAX_SOURCE_HEALTH_ENTRIES = 64


def _cap_crawl_errors(errors: Sequence[Any]) -> list[str]:
    return [str(err)[:MAX_CRAWL_ERROR_LEN] for err in list(errors)[:MAX_CRAWL_ERROR_ENTRIES]]


def _build_crawl_telemetry(
    bundle: "CrawlBundle",
    *,
    region_code: str,
    started_at_ts: float,
    finished_at_ts: float,
) -> dict[str, Any]:
    sources_ok = [str(s) for s in bundle.sources_ok if str(s).strip()]
    raw_errors = list(bundle.errors or ())
    capped_errors = _cap_crawl_errors(raw_errors)
    if not sources_ok:
        health = "failed"
    elif raw_errors:
        health = "degraded"
    else:
        health = "healthy"
    return {
        "region_code": region_code,
        "started_at": format_iso_utc(started_at_ts),
        "finished_at": format_iso_utc(finished_at_ts),
        "duration_ms": max(0, int(round((finished_at_ts - started_at_ts) * 1000.0))),
        "signals_crawled": len(bundle.signals),
        "keywords_added": len(bundle.keywords),
        "competitors_added": len(bundle.competitors),
        "sources_ok": sources_ok,
        "sources_ok_count": len(sources_ok),
        "crawl_errors": capped_errors,
        "crawl_errors_count": len(raw_errors),
        "source_health": health,
    }


def _update_source_health_map(
    existing: Any,
    crawl_telemetry: Mapping[str, Any],
    *,
    at: str,
) -> dict[str, dict[str, Any]]:
    health_map: dict[str, dict[str, Any]] = {}
    if isinstance(existing, Mapping):
        for k, v in existing.items():
            name = str(k).strip()
            if name and isinstance(v, Mapping):
                health_map[name] = dict(v)

    for raw_src in crawl_telemetry.get("sources_ok") or ():
        name = str(raw_src).strip()
        if not name:
            continue
        rec = dict(health_map.get(name) or {})
        rec["status"] = "ok"
        rec["last_seen_at"] = at
        rec["last_ok_at"] = at
        rec["ok_count"] = int(rec.get("ok_count") or 0) + 1
        rec.setdefault("error_count", 0)
        health_map[name] = rec

    for raw_err in _cap_crawl_errors(crawl_telemetry.get("crawl_errors") or ()):
        source_name = raw_err.partition(":")[0].strip() or "unknown"
        rec = dict(health_map.get(source_name) or {})
        rec["status"] = "error"
        rec["last_seen_at"] = at
        rec["last_error"] = raw_err
        rec["error_count"] = int(rec.get("error_count") or 0) + 1
        rec.setdefault("ok_count", 0)
        health_map[source_name] = rec

    if len(health_map) > MAX_SOURCE_HEALTH_ENTRIES:
        ordered = sorted(
            health_map.items(),
            key=lambda item: str(item[1].get("last_seen_at") or ""),
            reverse=True,
        )[:MAX_SOURCE_HEALTH_ENTRIES]
        health_map = dict(ordered)
    return health_map


def _latest_crawl_event_from_ledger(ledger: FactoryLedger | None) -> dict[str, Any] | None:
    if ledger is None or not hasattr(ledger, "list_events"):
        return None
    try:
        evs = ledger.list_events(kind="niche_researcher_crawl", limit=1)
    except Exception:
        return None
    if not evs:
        return None
    payload = evs[-1].payload
    return dict(payload) if isinstance(payload, Mapping) else None


def _summarize_promotions_from_ledger(ledger: FactoryLedger | None, *, recent_limit: int = 5) -> dict[str, Any]:
    if ledger is None or not hasattr(ledger, "summarize_niche_promotions"):
        return {"total": 0, "recent": []}
    try:
        summary = ledger.summarize_niche_promotions(recent_limit=recent_limit)
    except Exception:
        return {"total": 0, "recent": []}
    return dict(summary) if isinstance(summary, Mapping) else {"total": 0, "recent": []}


@dataclass
class CrawlBundle:
    """Aggregated raw intelligence gathered by Stage A SuperCrawler."""

    region_code: str
    focus_topic: str
    signals: list[dict[str, Any]]
    keywords: list[dict[str, Any]]
    competitors: list[dict[str, Any]]
    sources_ok: list[str]
    errors: list[str]


class SuperCrawler:
    """Multi-source leading-indicator crawler targeting regional weak signals."""

    def __init__(
        self,
        *,
        timeout_s: float = 15.0,
        fetch_fn: Callable[[str, float], bytes] | None = None,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self._fetch_fn = fetch_fn or (lambda url, t: _default_http_get(url, timeout_s=t))

    def _get_json(self, url: str) -> Any:
        raw = self._fetch_fn(url, self.timeout_s)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def _get_text(self, url: str) -> str:
        raw = self._fetch_fn(url, self.timeout_s)
        return raw.decode("utf-8", errors="replace")

    def crawl(
        self,
        *,
        region_code: str,
        focus_topic: str = "",
        region_context: Mapping[str, Any] | None = None,
    ) -> CrawlBundle:
        norm = _normalize_region(region_code)
        focus = focus_topic.strip()
        profile = (
            region_context.get("profile")
            if isinstance(region_context, Mapping) and isinstance(region_context.get("profile"), Mapping)
            else {}
        )
        lang = str(profile.get("language") or {"RU": "ru", "ES": "es", "US": "en"}.get(norm, "en"))
        currency = str(profile.get("currency") or {"RU": "RUB", "ES": "EUR", "US": "USD"}.get(norm, "USD"))

        signals: list[dict[str, Any]] = []
        keywords: list[dict[str, Any]] = []
        competitors: list[dict[str, Any]] = []
        sources_ok: list[str] = []
        errors: list[str] = []

        def _run_probe(name: str, fn: Callable[[], None]) -> None:
            try:
                fn()
                sources_ok.append(name)
            except Exception as exc:
                errors.append(f"{name}:{type(exc).__name__}:{str(exc)[:140]}")

        # 1. Region-specific primary leading-indicator probes
        if norm == "RU":
            _run_probe("habr_api_ru", lambda: self._crawl_habr_ru(focus, signals))
            _run_probe("vc_api_ru", lambda: self._crawl_vc_ru(signals))
            _run_probe("hh_ru_jobs", lambda: self._crawl_hh_ru(focus, signals, keywords))
            _run_probe("telegram_ru", lambda: self._crawl_telegram_ru(signals))
            seeds = [focus] if focus else [
                "автоматизация бизнеса",
                "сервис для маркетплейсов",
                "ai агент для",
                "учет для клиник",
            ]
            _run_probe("autocomplete_ru", lambda: self._crawl_autocomplete(seeds, "ru", "ru", keywords))
            _run_probe("hn_benchmark", lambda: self._crawl_hn_pain(focus or "microsaas automation", signals, tag="ask_hn"))
            _run_probe("github_competitors", lambda: self._crawl_github(focus or "telegram bot automation", currency, signals, competitors))
        elif norm == "ES":
            _run_probe("reddit_es", lambda: self._crawl_reddit("emprendedores+es+programacion", "reddit_es", signals))
            _run_probe("meneame_es", lambda: self._crawl_meneame_es(signals))
            seeds = [focus] if focus else [
                "software verifactu autonomos",
                "como automatizar",
                "crm para clinicas",
                "alternativa a",
            ]
            _run_probe("autocomplete_es", lambda: self._crawl_autocomplete(seeds, "es", "es", keywords))
            _run_probe("hn_benchmark", lambda: self._crawl_hn_pain(focus or "small business saas", signals, tag="show_hn"))
            _run_probe("github_competitors", lambda: self._crawl_github(focus or "verifactu OR facturae OR microsaas", currency, signals, competitors))
        else:
            _run_probe("hn_ask_us", lambda: self._crawl_hn_pain(focus, signals, tag="ask_hn"))
            _run_probe("hn_show_us", lambda: self._crawl_hn_pain(focus, signals, tag="show_hn"))
            _run_probe("reddit_us", lambda: self._crawl_reddit("SaaS+microsaas+smallbusiness", "reddit_us", signals))
            seeds = [focus] if focus else [
                "b2b workflow automation tool",
                "alternative to spreadsheets for",
                "ai agent for compliance",
            ]
            gl = norm.lower()[:2]
            _run_probe(f"autocomplete_{gl}", lambda: self._crawl_autocomplete(seeds, lang, gl, keywords))
            _run_probe("github_competitors", lambda: self._crawl_github(focus or "saas automation", currency, signals, competitors))

        # Deduplicate signals by URL
        deduped_signals: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for sig in sorted(signals, key=lambda item: float(item.get("engagement_score") or 0.0), reverse=True):
            url = str(sig.get("url") or "").strip()
            if not url or not url.startswith("https://") or url in seen_urls:
                continue
            seen_urls.add(url)
            deduped_signals.append(sig)

        return CrawlBundle(
            region_code=norm,
            focus_topic=focus,
            signals=deduped_signals[:180],
            keywords=keywords[:80],
            competitors=competitors[:50],
            sources_ok=sources_ok,
            errors=errors,
        )

    def _crawl_habr_ru(self, focus: str, out: list[dict[str, Any]]) -> None:
        if focus:
            q = urllib.parse.quote(focus)
            url = f"https://habr.com/kek/v2/articles/?query={q}&fl=ru&lang=ru&perPage=20&order=relevance"
        else:
            url = "https://habr.com/kek/v2/articles/?fl=ru&lang=ru&perPage=25&sort=rating"
        payload = self._get_json(url)
        refs = payload.get("articleRefs") if isinstance(payload, Mapping) else {}
        if not isinstance(refs, Mapping):
            return
        for aid, art in refs.items():
            if not isinstance(art, Mapping):
                continue
            title = _strip_html(str(art.get("titleHtml") or art.get("title") or ""))
            if not title:
                continue
            stats = art.get("statistics") if isinstance(art.get("statistics"), Mapping) else {}
            score = max(0, int(stats.get("score") or 0))
            comments = max(0, int(stats.get("commentsCount") or 0))
            views = max(0, int(stats.get("readingCount") or 0))
            lead = _strip_html(str((art.get("leadData") or {}).get("textHtml") or "")) if isinstance(art.get("leadData"), Mapping) else ""
            engagement = round(score * 2.5 + comments * 2.0 + views / 200.0, 2)
            out.append(
                {
                    "source_id": "habr_api_ru",
                    "signal_kind": "public_feed",
                    "title": title[:260],
                    "url": f"https://habr.com/ru/articles/{aid}/",
                    "summary": lead[:500],
                    "upvotes": score,
                    "comments": comments,
                    "views": views,
                    "engagement_score": engagement,
                    "published_at": str(art.get("timePublished") or "") or None,
                }
            )

    def _crawl_vc_ru(self, out: list[dict[str, Any]]) -> None:
        url = "https://api.vc.ru/v2.8/timeline?sorting=hotness&subsitesIds=0"
        payload = self._get_json(url)
        result = payload.get("result") if isinstance(payload, Mapping) else {}
        items = result.get("items") if isinstance(result, Mapping) else []
        if not isinstance(items, list):
            return
        for entry in items[:25]:
            data = entry.get("data") if isinstance(entry, Mapping) else None
            if not isinstance(data, Mapping):
                continue
            title = _strip_html(str(data.get("title") or ""))
            item_url = str(data.get("url") or "").strip()
            if not title or not item_url.startswith("https://"):
                continue
            counters = data.get("counters") if isinstance(data.get("counters"), Mapping) else {}
            likes = max(0, int((data.get("likes") or {}).get("summ") or 0)) if isinstance(data.get("likes"), Mapping) else 0
            comments = max(0, int(counters.get("comments") or 0))
            views = max(0, int(counters.get("hits") or 0))
            out.append(
                {
                    "source_id": "vc_api_ru",
                    "signal_kind": "pain_thread",
                    "title": title[:260],
                    "url": item_url,
                    "summary": _strip_html(str(data.get("intro") or ""))[:500],
                    "upvotes": likes,
                    "comments": comments,
                    "views": views,
                    "engagement_score": round(likes * 2.0 + comments * 2.5 + views / 250.0, 2),
                }
            )

    def _crawl_hh_ru(
        self,
        focus: str,
        signals_out: list[dict[str, Any]],
        keywords_out: list[dict[str, Any]],
    ) -> None:
        queries = [focus] if focus else [
            "автоматизация процессов",
            "менеджер маркетплейсов",
            "ИИ агент OR LLM",
            "152-ФЗ OR маркировка Честный знак",
        ]
        for q_text in queries[:4]:
            params = urllib.parse.urlencode({"text": q_text, "per_page": 10, "order_by": "publication_time"})
            payload = self._get_json(f"https://api.hh.ru/vacancies?{params}")
            if not isinstance(payload, Mapping):
                continue
            found = max(0, int(payload.get("found") or 0))
            keywords_out.append(
                {
                    "keyword": q_text,
                    "language": "ru",
                    "category": "b2b_demand",
                    "volume_confidence": "measured",
                    "job_postings_count": found,
                    "signal_mentions": min(found, 50),
                    "source": "hh_ru",
                }
            )
            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            for vac in items[:6]:
                if not isinstance(vac, Mapping):
                    continue
                name = str(vac.get("name") or "").strip()
                alt_url = str(vac.get("alternate_url") or "").strip()
                if not name or not alt_url.startswith("https://"):
                    continue
                emp = str((vac.get("employer") or {}).get("name") or "") if isinstance(vac.get("employer"), Mapping) else ""
                snippet = vac.get("snippet") if isinstance(vac.get("snippet"), Mapping) else {}
                req_txt = _strip_html(f"{snippet.get('requirement') or ''} {snippet.get('responsibility') or ''}")
                signals_out.append(
                    {
                        "source_id": "hh_ru",
                        "signal_kind": "job_demand",
                        "title": f"[HH.ru {found} jobs] {name} ({emp})"[:260],
                        "url": alt_url,
                        "summary": req_txt[:500],
                        "engagement_score": round(min(120.0, 15.0 + (found / 15.0)), 2),
                        "raw_metadata": {"found_total": found, "query": q_text, "employer": emp},
                    }
                )

    def _crawl_telegram_ru(self, out: list[dict[str, Any]]) -> None:
        for channel in ("vcnews", "habr_com"):
            html = self._get_text(f"https://t.me/s/{channel}")
            parser = _TelegramPreviewParser()
            parser.feed(html)
            for msg in parser.messages[-12:]:
                text = str(msg["text"])
                title = text.splitlines()[0][:180]
                views = int(msg["views"])
                out.append(
                    {
                        "source_id": f"tg_ru:{channel}",
                        "signal_kind": "pain_thread",
                        "title": title,
                        "url": str(msg["url"]),
                        "summary": text[:500],
                        "views": views,
                        "engagement_score": round(min(150.0, 8.0 + views / 150.0), 2),
                    }
                )

    def _crawl_meneame_es(self, out: list[dict[str, Any]]) -> None:
        xml_text = self._get_text("https://www.meneame.net/rss")
        if "<!DOCTYPE" in xml_text.upper() or "<!ENTITY" in xml_text.upper():
            return
        root = ET.fromstring(xml_text)
        ns = {"meneame": "http://meneame.net/faq-es.php"}
        for item in root.findall(".//item")[:20]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = _strip_html(item.findtext("description") or "")
            if not title or not link.startswith("https://"):
                continue
            votes = int(item.findtext("meneame:votes", default="0", namespaces=ns) or 0)
            comments = int(item.findtext("meneame:comments", default="0", namespaces=ns) or 0)
            eng = round(votes * 1.5 + comments * 2.0, 2) if (votes or comments) else 10.0
            out.append(
                {
                    "source_id": "meneame_es",
                    "signal_kind": "public_feed",
                    "title": title[:260],
                    "url": link,
                    "summary": desc[:500],
                    "upvotes": votes,
                    "comments": comments,
                    "engagement_score": eng,
                }
            )

    def _crawl_hn_pain(self, focus: str, out: list[dict[str, Any]], *, tag: str = "ask_hn") -> None:
        params: dict[str, Any] = {"tags": tag, "hitsPerPage": 25}
        if focus:
            params["query"] = focus
        url = f"https://hn.algolia.com/api/v1/search_by_date?{urllib.parse.urlencode(params)}"
        payload = self._get_json(url)
        hits = payload.get("hits") if isinstance(payload, Mapping) else []
        if not isinstance(hits, list):
            return
        for hit in hits:
            if not isinstance(hit, Mapping):
                continue
            title = str(hit.get("title") or "").strip()
            oid = str(hit.get("objectID") or "").strip()
            link = str(hit.get("url") or "").strip()
            if not link.startswith("https://"):
                link = f"https://news.ycombinator.com/item?id={oid}" if oid else ""
            if not title or not link:
                continue
            pts = max(0, int(hit.get("points") or 0))
            cmts = max(0, int(hit.get("num_comments") or 0))
            out.append(
                {
                    "source_id": f"hn_{tag}",
                    "signal_kind": "pain_thread" if tag == "ask_hn" else "public_feed",
                    "title": title[:260],
                    "url": link,
                    "summary": _strip_html(str(hit.get("story_text") or ""))[:500],
                    "upvotes": pts,
                    "comments": cmts,
                    "engagement_score": round(pts + cmts * 1.5, 2),
                    "published_at": str(hit.get("created_at") or "") or None,
                }
            )

    def _crawl_reddit(self, subreddits: str, source_id: str, out: list[dict[str, Any]]) -> None:
        url = f"https://www.reddit.com/r/{subreddits}/hot.json?limit=25"
        payload = self._get_json(url)
        children = ((payload.get("data") or {}).get("children") or []) if isinstance(payload, Mapping) else []
        for child in children:
            post = child.get("data") if isinstance(child, Mapping) else None
            if not isinstance(post, Mapping):
                continue
            title = str(post.get("title") or "").strip()
            perma = str(post.get("permalink") or "").strip()
            link = f"https://www.reddit.com{perma}" if perma.startswith("/") else ""
            if not title or not link:
                continue
            ups = max(0, int(post.get("ups") or 0))
            cmts = max(0, int(post.get("num_comments") or 0))
            out.append(
                {
                    "source_id": source_id,
                    "signal_kind": "pain_thread",
                    "title": title[:260],
                    "url": link,
                    "summary": str(post.get("selftext") or "").strip()[:500],
                    "upvotes": ups,
                    "comments": cmts,
                    "engagement_score": round(ups * 1.2 + cmts * 2.0, 2),
                }
            )

    def _crawl_autocomplete(
        self,
        seeds: Sequence[str],
        lang: str,
        gl: str,
        keywords_out: list[dict[str, Any]],
    ) -> None:
        for seed in seeds[:5]:
            clean = seed.strip()
            if not clean:
                continue
            params = urllib.parse.urlencode({"client": "firefox", "hl": lang, "gl": gl, "q": clean})
            data = self._get_json(f"https://suggestqueries.google.com/complete/search?{params}")
            suggestions = (
                [str(s).strip() for s in data[1] if str(s).strip()][:12]
                if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list)
                else []
            )
            keywords_out.append(
                {
                    "keyword": clean,
                    "language": lang,
                    "category": "search_intent",
                    "volume_confidence": "proxy",
                    "autocomplete_suggestions": suggestions,
                    "signal_mentions": max(1, len(suggestions)),
                    "source": "google_autocomplete",
                }
            )

    def _crawl_github(
        self,
        query: str,
        currency: str,
        signals_out: list[dict[str, Any]],
        competitors_out: list[dict[str, Any]],
    ) -> None:
        params = urllib.parse.urlencode({"q": query, "sort": "updated", "order": "desc", "per_page": 12})
        payload = self._get_json(f"https://api.github.com/search/repositories?{params}")
        items = payload.get("items") if isinstance(payload, Mapping) else []
        if not isinstance(items, list):
            return
        for repo in items[:10]:
            if not isinstance(repo, Mapping):
                continue
            name = str(repo.get("full_name") or "").strip()
            html_url = str(repo.get("html_url") or "").strip()
            if not name or not html_url.startswith("https://"):
                continue
            stars = max(0, int(repo.get("stargazers_count") or 0))
            issues = max(0, int(repo.get("open_issues_count") or 0))
            desc = str(repo.get("description") or "").strip()
            signals_out.append(
                {
                    "source_id": "github_rising",
                    "signal_kind": "github_issue",
                    "title": f"{name}: {desc}"[:260] if desc else name,
                    "url": html_url,
                    "summary": f"Stars: {stars}, Open issues: {issues}. {desc}"[:500],
                    "upvotes": stars,
                    "comments": issues,
                    "engagement_score": round(min(200.0, stars * 0.4 + issues * 1.5), 2),
                }
            )
            competitors_out.append(
                {
                    "domain": f"github.com/{name.lower()}",
                    "name": name,
                    "url": html_url,
                    "pricing_model": "open_source",
                    "min_price_local": "0",
                    "currency": currency,
                    "review_count": stars,
                    "weaknesses": [f"{issues} open GitHub issues / self-hosted setup friction"] if issues > 5 else [],
                    "source": "github_api",
                }
            )


# ---------------------------------------------------------------------------
# Stage B & C: Isolated Headless AGY Runner (Helium Triage + Neon XHigh)
# ---------------------------------------------------------------------------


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
    except subprocess.TimeoutExpired:
        pass


def _default_agy_runner(
    prompt: str,
    *,
    model: str,
    timeout_s: float,
    env_path: Path | None = None,
) -> tuple[int, str, str]:
    cmd = [
        "agy",
        *agy_model_args(model),
        "--no-server",
        "--settings",
        _PURE_REASONING_AGY_SETTINGS,
        "--disable-slash-commands",
        "--output-format",
        "stream-json",
        "--print",
        prompt,
    ]
    env = _cleanup_audit_env(env_path=env_path)
    env.pop(ENV_API_TOKEN, None)
    env.pop("NICHE_FINDER_FACTORY_TOKEN", None)
    with tempfile.TemporaryDirectory(prefix="factory-niche-agy-home-") as iso_home_str:
        prepare_isolated_agy_home(Path(iso_home_str))
        env["HOME"] = iso_home_str
        try:
            proc = subprocess.Popen(
                cmd,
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


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except ValueError:
        pass
    for match in _CODE_FENCE_RE.finditer(text):
        try:
            loaded = json.loads(match.group(1).strip())
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            continue
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            loaded = json.loads(text[start : end + 1])
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            pass
    return None


_LANGUAGE_LABELS: dict[str, str] = {
    "ru": "Russian (Русский)",
    "es": "Spanish (Español)",
    "en": "English",
    "de": "German (Deutsch)",
    "fr": "French (Français)",
    "pt": "Portuguese (Português)",
    "tr": "Turkish (Türkçe)",
    "pl": "Polish (Polski)",
    "uk": "Ukrainian (Українська)",
    "ja": "Japanese (日本語)",
    "ko": "Korean (한국어)",
    "zh": "Chinese (中文)",
}

_REGION_DEFAULT_LANGUAGES: dict[str, str] = {
    "RU": "ru",
    "ES": "es",
}


def _resolve_region_language(
    region_code: str,
    profile: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    raw_lang = ""
    if isinstance(profile, Mapping):
        raw_lang = str(profile.get("language") or "").strip()
    if raw_lang:
        primary = re.split(r"[-_]", raw_lang, maxsplit=1)[0].strip().lower()
    else:
        primary = ""
    if not primary:
        norm_region = str(region_code or "").strip().upper()
        primary = _REGION_DEFAULT_LANGUAGES.get(norm_region, "en")
    label = _LANGUAGE_LABELS.get(primary, f"native language ({primary})")
    return primary, label


def _build_triage_prompt(bundle: CrawlBundle, *, region_language: str | None = None) -> str:
    lang_code, lang_label = _resolve_region_language(
        bundle.region_code,
        {"language": region_language} if region_language else None,
    )
    compact_signals = [
        {
            "idx": idx,
            "source_id": s.get("source_id"),
            "kind": s.get("signal_kind"),
            "title": s.get("title"),
            "url": s.get("url"),
            "eng": s.get("engagement_score"),
            "summary": str(s.get("summary") or "")[:200],
        }
        for idx, s in enumerate(bundle.signals[:90])
    ]
    return (
        "You are a fast market-signal triage analyst. Compress the crawled signals below for region "
        f"{bundle.region_code} (focus: {bundle.focus_topic or 'general emerging niches'}) by removing "
        "news fluff and picking the 20 highest-signal weak indicators of unmet B2B/prosumer pain, "
        "regulatory friction, incumbent hate, or hiring spikes.\n"
        f"Write `emerging_themes[].theme` and `emerging_themes[].why_interesting` in natural {lang_label} "
        f"(language=\"{lang_code}\").\n"
        "Respond ONLY with a JSON object: "
        '{"selected_indices": [int, ...], "emerging_themes": [{"theme": str, "why_interesting": str, "indices": [int]}]}\n\n'
        + json.dumps(compact_signals, ensure_ascii=False)
    )


def _build_neon_synthesis_prompt(
    *,
    bundle: CrawlBundle,
    curated_signals: Sequence[Mapping[str, Any]],
    triage_themes: Sequence[Mapping[str, Any]],
    region_context: Mapping[str, Any],
    max_opportunities: int,
) -> str:
    raw_profile = region_context.get("profile") if isinstance(region_context, Mapping) else None
    profile_map = raw_profile if isinstance(raw_profile, Mapping) else None
    lang_code, lang_label = _resolve_region_language(bundle.region_code, profile_map)
    payload = {
        "region_code": bundle.region_code,
        "target_language_code": lang_code,
        "target_language_name": lang_label,
        "focus_topic": bundle.focus_topic,
        "max_opportunities": max_opportunities,
        "region_profile": region_context.get("profile") or {"code": bundle.region_code},
        "existing_slugs_do_not_repeat": list(region_context.get("existing_slugs") or [])[:60],
        "dismissed_or_snoozed_do_not_repeat": list(region_context.get("suppressed_fingerprints") or [])[:60],
        "existing_titles_do_not_repeat": list(region_context.get("existing_titles") or [])[:25],
        "triage_themes": list(triage_themes)[:10],
        "crawled_signals": [
            {
                "source_id": s.get("source_id"),
                "signal_kind": s.get("signal_kind"),
                "title": s.get("title"),
                "url": s.get("url"),
                "engagement": s.get("engagement_score"),
                "summary": str(s.get("summary") or "")[:320],
            }
            for s in curated_signals[:35]
        ],
        "crawled_keyword_demand": bundle.keywords[:30],
        "crawled_competitors": bundle.competitors[:20],
    }
    schema_hint = {
        "result_summary": "1-2 sentence synthesis summary",
        "opportunities": [
            {
                "title": "Specific, crisp product niche title (not generic blog headline)",
                "slug": "kebab-case-unique-slug",
                "category": "micro_saas|local_smb|automation|developer_tools|productivity",
                "origin_type": "pre_public_thesis",
                "confidence_level": "hypothesis|proxy|measured",
                "trend_stage": "pre_trend|accelerating",
                "keywords": ["6-12 concrete search & domain keywords"],
                "domestic_score": 82.0,
                "velocity_score": 76.0,
                "arbitrage_score": 74.0,
                "arbitrage_rationale": "Why this gap exists in this specific region right now",
                "dossier": {
                    "content_language": lang_code,
                    "origin_type": "pre_public_thesis",
                    "confidence_level": "hypothesis|proxy|measured",
                    "executive_summary": "2-3 sentence high-conviction thesis",
                    "problem_statement": "Exact painful manual workflow, who suffers, current cost",
                    "why_now_catalyst": "Specific regulatory, platform, AI-cost, or incumbent shift happening now",
                    "target_buyer": "Exact ICP and decision maker",
                    "saturation_level": "blue_ocean|fragmented|crowded|regulatory_moat",
                    "demand_metrics": {
                        "monthly_search_est": 2400,
                        "volume_confidence": "proxy|measured|estimated|hypothesis",
                        "trend_30d_pct": 35.0,
                        "job_postings_count": 45,
                        "autocomplete_count": 8,
                        "engagement_total": 180.0,
                        "signal_sources_count": 3,
                        "mentions_count": 6,
                    },
                    "competitors": [
                        {
                            "name": "Incumbent name",
                            "domain": "example.com",
                            "url": "https://example.com",
                            "pricing_model": "subscription",
                            "price_local": "3,900 RUB/mo",
                            "weakness": "Specific gap users hate",
                        }
                    ],
                    "unit_economics": {
                        "pricing_model": "B2B SaaS subscription",
                        "price_range_local": "2,900-7,900 RUB/mo",
                        "currency": "RUB|EUR|USD",
                        "solo_arr_12m_est": "2.4M-6M RUB ARR",
                        "acquisition_channels": ["channel 1", "channel 2"],
                        "regional_payment_compliance": "Exact local payment & compliance path",
                    },
                    "mvp_blueprint": {
                        "timeline_weeks": 2,
                        "core_features": ["feature 1", "feature 2", "feature 3"],
                        "first_10_customers": "Concrete outbound/community playbook",
                        "validation_48h_test": "Falsifiable 48-hour test before writing full code",
                    },
                    "counter_thesis": ["Specific risk 1", "Specific risk 2"],
                    "evidence_citations": [
                        {
                            "title": "Exact crawled signal title",
                            "url": "MUST BE COPIED VERBATIM FROM crawled_signals[].url",
                            "source_id": "source_id",
                            "signal_kind": "signal_kind",
                            "snippet": "Why this signal supports the pre-public thesis",
                        }
                    ],
                },
            }
        ],
    }
    return (
        "You are an elite Venture Market Intelligence & Pre-Public Niche Strategist operating at maximum depth.\n"
        f"Your mission: synthesize {min(3, max_opportunities)} to {max_opportunities} ORIGINAL, NON-OBVIOUS, "
        f"PRE-PUBLIC or EARLY-EMERGING software/micro-SaaS opportunities specifically for region {bundle.region_code} "
        "that are NOT yet crowded public SaaS categories.\n\n"
        "STRICT RULES:\n"
        "1. Cross-link weak leading indicators (job hiring spikes, incumbent complaints, regulatory deadlines, "
        "GitHub gaps, autocomplete phrasing, and global->local lags) to discover whitespace BEFORE it becomes mainstream.\n"
        "2. NEVER repeat any slug or title in `existing_slugs_do_not_repeat`, `existing_titles_do_not_repeat`, "
        "or `dismissed_or_snoozed_do_not_repeat`.\n"
        "3. ANTI-HALLUCINATION: Every `evidence_citations[].url` MUST be copied verbatim from `crawled_signals[].url` below. "
        "Do NOT invent fake URLs. Label unmeasured estimates honestly (`hypothesis` or `estimated`) and measured HH.ru/demand counts (`measured`/`proxy`).\n"
        f"4. NATIVE LANGUAGE MANDATE: ALL human-readable fields (`result_summary`, `title`, `arbitrage_rationale`, "
        "`dossier.executive_summary`, `dossier.problem_statement`, `dossier.why_now_catalyst`, `dossier.target_buyer`, "
        "`competitors[].weakness`, `unit_economics.pricing_model`, `unit_economics.price_range_local`, "
        "`unit_economics.solo_arr_12m_est`, `unit_economics.acquisition_channels`, `unit_economics.regional_payment_compliance`, "
        "`mvp_blueprint.core_features`, `mvp_blueprint.first_10_customers`, `mvp_blueprint.validation_48h_test`, "
        f"`counter_thesis`, `evidence_citations[].snippet`) MUST be written in natural, idiomatic {lang_label} "
        f'(`language="{lang_code}"`). For non-English regions (e.g., RU -> Russian, ES -> Spanish), do NOT write English prose; '
        "keep only proper brand/API names or domain acronyms where standard locally. "
        f"Keep `slug` (ASCII kebab-case), `dossier.content_language` (`{lang_code}`), `currency` (`RUB`/`EUR`/`USD`), and canonical machine enums "
        "(`category`, `origin_type`, `confidence_level`, `trend_stage`, `saturation_level`, `volume_confidence`) strictly in their exact ASCII schema values.\n"
        "5. Every opportunity MUST include a real `counter_thesis` (why it could fail) and a concrete `validation_48h_test`.\n"
        "6. Respond ONLY with a single valid JSON object matching this exact schema:\n"
        + json.dumps(schema_hint, ensure_ascii=False)
        + "\n\nRESEARCH DATA PACKET:\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def _ground_and_validate_opportunities(
    raw_opps: Sequence[Any],
    *,
    crawled_signals: Sequence[Mapping[str, Any]],
    max_opportunities: int,
    region_language: str = "en",
) -> list[dict[str, Any]]:
    """Enforce zero hallucinated citation URLs and strict schema structure before ingest."""
    resolved_lang, _ = _resolve_region_language("", {"language": region_language})
    by_url: dict[str, Mapping[str, Any]] = {}
    for sig in crawled_signals:
        u = str(sig.get("url") or "").strip()
        if u.startswith("https://"):
            by_url[u] = sig

    fallback_citations = [
        {
            "title": str(sig.get("title") or "")[:200],
            "url": str(sig.get("url") or ""),
            "source_id": str(sig.get("source_id") or "factory_crawler"),
            "signal_kind": str(sig.get("signal_kind") or "public_feed"),
            "snippet": str(sig.get("summary") or "")[:240],
        }
        for sig in crawled_signals[:3]
        if str(sig.get("url") or "").startswith("https://")
    ]

    cleaned: list[dict[str, Any]] = []
    for item in raw_opps[:max_opportunities]:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip()
        if len(title) < 3:
            continue
        raw_dossier = item.get("dossier")
        dossier = dict(raw_dossier) if isinstance(raw_dossier, Mapping) else {}
        raw_cits = dossier.get("evidence_citations")
        verified_cits: list[dict[str, Any]] = []
        if isinstance(raw_cits, Sequence) and not isinstance(raw_cits, (str, bytes)):
            for cit in raw_cits[:8]:
                if not isinstance(cit, Mapping):
                    continue
                cit_url = str(cit.get("url") or "").strip()
                if cit_url in by_url:
                    src = by_url[cit_url]
                    verified_cits.append(
                        {
                            "title": str(cit.get("title") or src.get("title") or cit_url)[:220],
                            "url": cit_url,
                            "source_id": str(cit.get("source_id") or src.get("source_id") or "factory_crawler"),
                            "signal_kind": str(cit.get("signal_kind") or src.get("signal_kind") or "public_feed"),
                            "snippet": str(cit.get("snippet") or src.get("summary") or "")[:360],
                        }
                    )
        if not verified_cits and fallback_citations:
            verified_cits = list(fallback_citations[:2])

        dossier["evidence_citations"] = verified_cits
        raw_lang = str(dossier.get("content_language") or dossier.get("language") or "").strip()
        dossier["content_language"] = (
            _resolve_region_language("", {"language": raw_lang})[0] if raw_lang else resolved_lang
        )
        dossier.pop("language", None)
        dossier.setdefault("origin_type", "pre_public_thesis")
        dossier.setdefault("confidence_level", "hypothesis")
        dossier.setdefault("saturation_level", "blue_ocean")

        cleaned.append(
            {
                "title": title[:240],
                "slug": str(item.get("slug") or "").strip()[:100],
                "category": str(item.get("category") or "micro_saas").strip()[:60],
                "origin_type": "pre_public_thesis",
                "confidence_level": str(item.get("confidence_level") or dossier.get("confidence_level") or "hypothesis"),
                "trend_stage": str(item.get("trend_stage") or "pre_trend"),
                "keywords": [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()][:16],
                "domestic_score": _clamp_float(item.get("domestic_score"), 78.0, 0.0, 100.0),
                "velocity_score": _clamp_float(item.get("velocity_score"), 72.0, 0.0, 100.0),
                "arbitrage_score": _clamp_float(item.get("arbitrage_score"), 70.0, 0.0, 100.0),
                "arbitrage_rationale": str(item.get("arbitrage_rationale") or "")[:500],
                "dossier": dossier,
            }
        )
    return cleaned


def _clamp_float(val: Any, default: float, low: float, high: float) -> float:
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return round(max(low, min(high, parsed)), 2)


# ---------------------------------------------------------------------------
# Main Orchestrator: NicheResearcher (06:00 MSK Cron + On-Demand Wake)
# ---------------------------------------------------------------------------


class NicheResearcher:
    """Factory watcher executing scheduled 06:00 MSK & on-demand Neon XHigh research."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        config_path: str | Path | None = None,
        api_client: NicheFinderApiClient | None = None,
        crawler: SuperCrawler | None = None,
        agy_runner: Callable[..., tuple[int, str, str]] | None = None,
        env: Mapping[str, str] | None = None,
        env_path: Path | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.ledger = ledger
        self.config_path = config_path
        self._explicit_api_client = api_client
        self._explicit_crawler = crawler
        self._agy_runner = agy_runner or _default_agy_runner
        self._env = env
        self._env_path = env_path
        self.now_fn = now_fn or time.time
        self._last_poll_at: float = 0.0

    def _wake_path(self, cfg: NicheResearcherConfig) -> Path:
        if cfg.wake_file:
            return Path(cfg.wake_file).expanduser()
        return default_niche_research_wake_path(self._env)

    def _state_path(self, cfg: NicheResearcherConfig) -> Path:
        if cfg.state_file:
            return Path(cfg.state_file).expanduser()
        return default_niche_researcher_state_path(self._env)

    def _load_state(self, cfg: NicheResearcherConfig) -> dict[str, Any]:
        path = self._state_path(cfg)
        if not path.is_file():
            return {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self, cfg: NicheResearcherConfig, state: Mapping[str, Any]) -> None:
        _atomic_write_json(self._state_path(cfg), state, mode=0o600)

    def _worker_id(self, cfg: NicheResearcherConfig) -> str:
        if cfg.worker_id:
            return cfg.worker_id
        return f"factory-niche-{socket.gethostname()}"

    def _client(self, cfg: NicheResearcherConfig) -> NicheFinderApiClient:
        if self._explicit_api_client is not None:
            return self._explicit_api_client
        token = load_niche_api_token(env=self._env, env_path=self._env_path)
        return NicheFinderApiClient(base_url=cfg.base_url, token=token, timeout_s=25.0)

    def _crawler(self, cfg: NicheResearcherConfig) -> SuperCrawler:
        if self._explicit_crawler is not None:
            return self._explicit_crawler
        return SuperCrawler(timeout_s=cfg.crawler_timeout_s)

    def has_pending_wake(self, cfg: NicheResearcherConfig | None = None) -> bool:
        active = cfg or load_niche_researcher_config(self.config_path, env=self._env)
        return has_research_wake_marker(wake_path=self._wake_path(active), env=self._env)

    def _record_agy_usage(
        self,
        *,
        job_id: str,
        role: str,
        requested_model: str,
        parsed_stream: Mapping[str, Any],
    ) -> dict[str, Any]:
        model = str(parsed_stream.get("model") or "").strip()
        if not model or model == "unknown":
            model = requested_model
        usage = parsed_stream.get("usage")
        if not isinstance(usage, Mapping):
            return {"model": model, "recorded": False}
        if not getattr(self.ledger, "read_only", False):
            try:
                self.ledger.record_token_usage(
                    lane_id=job_id,
                    scope="niche_researcher",
                    runtime="agy",
                    role=role,
                    model=model,
                    session_id=str(parsed_stream.get("conversation_id") or ""),
                    status="observed",
                    input_tokens=int(usage.get("input_tokens") or 0),
                    cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                    cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
                    api_calls=max(1, int(parsed_stream.get("api_calls") or 1)),
                    cost_usd=float(usage["cost_usd"]) if usage.get("cost_usd") is not None else None,
                    source="agy_stream_json",
                )
            except Exception:
                pass
        return {
            "model": model,
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
            "recorded": True,
        }

    def _due_schedule_slot(
        self,
        cfg: NicheResearcherConfig,
        state: Mapping[str, Any],
        now_ts: float,
    ) -> str | None:
        if not cfg.allow_scheduled_run:
            return None
        last_ts = float(state.get("last_scheduled_ts") or 0.0)
        if last_ts <= 0.0:
            # Anchor lookback to just before today's start so fresh installs don't backfill yesterday
            tz_obj, _ = resolve_timezone(cfg.schedule_tz)
            local_now = datetime.fromtimestamp(now_ts, tz=tz_obj)
            day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            after_ts = day_start - 1.0
        else:
            after_ts = last_ts
        due_dt = latest_due_slot(
            cfg.schedule_cron,
            cfg.schedule_tz,
            now_ts=now_ts,
            after_ts=after_ts,
            max_lookback_hours=DEFAULT_MAX_LOOKBACK_HOURS,
        )
        if due_dt is None:
            return None
        slot_key = format_slot_key(due_dt)
        if slot_key == str(state.get("last_scheduled_slot_key") or ""):
            return None
        return slot_key

    def execute_job(
        self,
        *,
        cfg: NicheResearcherConfig,
        client: NicheFinderApiClient,
        job: Mapping[str, Any],
        region_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Run Stages A -> B -> C -> D for a single claimed Deep Research job."""
        worker_id = self._worker_id(cfg)
        job_id = str(job.get("id") or "")
        region_code = _normalize_region(str(job.get("region_code") or cfg.default_region))
        raw_profile = region_context.get("profile") if isinstance(region_context, Mapping) else None
        region_lang_code, _ = _resolve_region_language(
            region_code,
            raw_profile if isinstance(raw_profile, Mapping) else None,
        )
        focus_topic = str(job.get("focus_topic") or "").strip()
        max_opps = max(1, min(15, int(job.get("max_opportunities") or cfg.max_opportunities)))
        synth_model = str(job.get("model_tier") or cfg.synthesis_model or DEFAULT_SYNTHESIS_MODEL).strip()
        telemetry_summary: dict[str, Any] = {}
        crawl_telemetry: dict[str, Any] | None = None

        try:
            # Stage A: Multi-source regional Super Crawl
            client.report_progress(
                job_id,
                worker_id=worker_id,
                status="crawling",
                progress_pct=20,
                progress_message=f"Crawling leading indicators across {region_code} sources",
                stage_detail={"region_code": region_code, "focus_topic": focus_topic},
                lease_seconds=cfg.lease_seconds,
            )
            crawl_started_at = float(self.now_fn())
            bundle = self._crawler(cfg).crawl(
                region_code=region_code,
                focus_topic=focus_topic,
                region_context=region_context,
            )
            crawl_finished_at = float(self.now_fn())
            crawl_telemetry = _build_crawl_telemetry(
                bundle,
                region_code=region_code,
                started_at_ts=crawl_started_at,
                finished_at_ts=crawl_finished_at,
            )
            telemetry_summary["crawl"] = crawl_telemetry

            # Stage B: Optional Helium triage compression
            curated_signals: list[dict[str, Any]] = list(bundle.signals[:35])
            triage_themes: list[dict[str, Any]] = []
            if cfg.use_helium_triage and len(bundle.signals) > 15:
                client.report_progress(
                    job_id,
                    worker_id=worker_id,
                    status="triaging",
                    progress_pct=42,
                    progress_message=(
                        f"Triaging {len(bundle.signals)} signals with {cfg.crawler_triage_model}"
                    ),
                    stage_detail={
                        "signals_crawled": len(bundle.signals),
                        "sources_ok": bundle.sources_ok,
                    },
                    lease_seconds=cfg.lease_seconds,
                )
                rc_t, out_t, _err_t = self._agy_runner(
                    _build_triage_prompt(bundle, region_language=region_lang_code),
                    model=cfg.crawler_triage_model,
                    timeout_s=cfg.triage_timeout_s,
                    env_path=self._env_path,
                )
                if rc_t == 0 and out_t.strip():
                    parsed_stream_t = parse_agy_stream_json(out_t.splitlines(), {})
                    telemetry_summary["triage"] = self._record_agy_usage(
                        job_id=job_id,
                        role="crawler_triage",
                        requested_model=cfg.crawler_triage_model,
                        parsed_stream=parsed_stream_t,
                    )
                    text_t = str(parsed_stream_t.get("assistant_text") or "").strip() or out_t
                    triage_json = _extract_json_object(text_t)
                    if triage_json is not None:
                        sel = triage_json.get("selected_indices")
                        if isinstance(sel, list):
                            picked = [
                                bundle.signals[int(i)]
                                for i in sel
                                if isinstance(i, int) and 0 <= i < len(bundle.signals)
                            ]
                            if picked:
                                curated_signals = picked[:35]
                        raw_themes = triage_json.get("emerging_themes")
                        if isinstance(raw_themes, list):
                            triage_themes = [t for t in raw_themes if isinstance(t, dict)][:10]

            # Stage C: Frontier Pre-Public Synthesis with Gemini Neon (XHigh)
            client.report_progress(
                job_id,
                worker_id=worker_id,
                status="synthesizing",
                progress_pct=65,
                progress_message=f"Synthesizing pre-public whitespace dossiers with {synth_model}",
                stage_detail={
                    "model": synth_model,
                    "curated_signals": len(curated_signals),
                    "keywords_found": len(bundle.keywords),
                    "competitors_found": len(bundle.competitors),
                },
                lease_seconds=cfg.lease_seconds,
            )
            synth_prompt = _build_neon_synthesis_prompt(
                bundle=bundle,
                curated_signals=curated_signals,
                triage_themes=triage_themes,
                region_context=region_context,
                max_opportunities=max_opps,
            )
            rc_s, out_s, err_s = self._agy_runner(
                synth_prompt,
                model=synth_model,
                timeout_s=cfg.synthesis_timeout_s,
                env_path=self._env_path,
            )
            if rc_s != 0:
                raise RuntimeError(f"Neon synthesis failed (rc={rc_s}): {err_s[:300]}")

            parsed_stream_s = parse_agy_stream_json(out_s.splitlines(), {})
            telemetry_summary["synthesis"] = self._record_agy_usage(
                job_id=job_id,
                role="neon_researcher",
                requested_model=synth_model,
                parsed_stream=parsed_stream_s,
            )
            text_s = str(parsed_stream_s.get("assistant_text") or "").strip() or out_s
            synth_json = _extract_json_object(text_s)
            if synth_json is None or not isinstance(synth_json.get("opportunities"), list):
                raise RuntimeError("Neon synthesis returned non-JSON or missing opportunities array")

            # Stage D: Strict Citation Grounding & Submission
            client.report_progress(
                job_id,
                worker_id=worker_id,
                status="verifying",
                progress_pct=90,
                progress_message="Verifying citation URLs against crawled evidence and ingesting dossiers",
                lease_seconds=cfg.lease_seconds,
            )
            verified_opps = _ground_and_validate_opportunities(
                synth_json["opportunities"],
                crawled_signals=bundle.signals,
                max_opportunities=max_opps,
                region_language=region_lang_code,
            )
            if not verified_opps:
                raise RuntimeError("Neon synthesis yielded zero valid opportunity dossiers")

            summary = str(synth_json.get("result_summary") or "").strip() or (
                f"{synth_model} synthesized {len(verified_opps)} pre-public {region_code} dossiers "
                f"from {len(bundle.signals)} crawled signals."
            )
            completed = client.complete_job(
                job_id,
                worker_id=worker_id,
                signals=bundle.signals,
                keywords=bundle.keywords,
                competitors=bundle.competitors,
                opportunities=verified_opps,
                result_summary=summary,
                model_used=str(telemetry_summary.get("synthesis", {}).get("model") or synth_model),
                telemetry=telemetry_summary,
            )
            return {
                "ok": True,
                "job_id": job_id,
                "region_code": region_code,
                "signals_crawled": len(bundle.signals),
                "keywords_added": len(bundle.keywords),
                "competitors_added": len(bundle.competitors),
                "opportunities_created": len(verified_opps),
                "sources_ok": bundle.sources_ok,
                "crawl_errors": bundle.errors,
                "crawl_telemetry": crawl_telemetry,
                "model_used": str(telemetry_summary.get("synthesis", {}).get("model") or synth_model),
                "completed": completed,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            try:
                client.fail_job(job_id, worker_id=worker_id, error_message=err_msg)
            except Exception:
                pass
            failure_out: dict[str, Any] = {
                "ok": False,
                "job_id": job_id,
                "region_code": region_code,
                "error": err_msg,
            }
            if crawl_telemetry is not None:
                failure_out["crawl_telemetry"] = crawl_telemetry
            return failure_out

    def tick(self, *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
        """Poll Niche Finder for on-demand jobs or fire the daily 06:00 MSK schedule."""
        cfg = load_niche_researcher_config(self.config_path, env=self._env)
        now_ts = float(self.now_fn())
        self._last_poll_at = now_ts

        if not force and (not cfg.enabled or cfg.paused):
            return {"ok": True, "skipped": True, "reason": "paused" if cfg.paused else "disabled"}

        wake_data = consume_research_wake_marker(wake_path=self._wake_path(cfg), env=self._env)
        state = self._load_state(cfg)
        due_slot_key = self._due_schedule_slot(cfg, state, now_ts)

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "wake_detected": wake_data is not None,
                "due_slot_key": due_slot_key,
                "worker_id": self._worker_id(cfg),
            }

        client = self._client(cfg)
        claim_resp = client.claim_job(
            worker_id=self._worker_id(cfg),
            lease_seconds=cfg.lease_seconds,
            create_scheduled_if_idle=bool(due_slot_key),
        )
        job = claim_resp.get("job")
        if not isinstance(job, Mapping):
            return {
                "ok": True,
                "skipped": True,
                "reason": "no_queued_jobs",
                "wake_detected": wake_data is not None,
                "due_slot_key": due_slot_key,
            }

        if due_slot_key and str(job.get("trigger") or "") == "scheduled_0600":
            state["last_scheduled_slot_key"] = due_slot_key
            state["last_scheduled_ts"] = now_ts
            self._save_state(cfg, state)

        region_ctx = claim_resp.get("region_context")
        result = self.execute_job(
            cfg=cfg,
            client=client,
            job=job,
            region_context=region_ctx if isinstance(region_ctx, Mapping) else {},
        )
        run_at = format_iso_utc(now_ts)
        job_id_str = str(job.get("id") or "")
        crawl_telemetry = result.get("crawl_telemetry")
        state["last_run_at"] = run_at
        state["last_job_id"] = job_id_str
        state["last_ok"] = bool(result.get("ok"))
        recent_entry: dict[str, Any] = {
            "job_id": result.get("job_id"),
            "region_code": result.get("region_code"),
            "ok": result.get("ok"),
            "opportunities_created": result.get("opportunities_created", 0),
            "at": run_at,
            "error": result.get("error"),
            "model_used": result.get("model_used"),
        }
        if isinstance(crawl_telemetry, Mapping):
            crawl_record = {
                **dict(crawl_telemetry),
                "job_id": job_id_str,
                "at": run_at,
            }
            state["last_crawl"] = crawl_record
            state["source_health"] = _update_source_health_map(
                state.get("source_health"),
                crawl_telemetry,
                at=run_at,
            )
            recent_entry.update(
                {
                    "signals_crawled": int(crawl_telemetry.get("signals_crawled") or 0),
                    "keywords_added": int(crawl_telemetry.get("keywords_added") or 0),
                    "competitors_added": int(crawl_telemetry.get("competitors_added") or 0),
                    "sources_ok": list(crawl_telemetry.get("sources_ok") or ()),
                    "sources_ok_count": int(crawl_telemetry.get("sources_ok_count") or 0),
                    "crawl_errors": _cap_crawl_errors(crawl_telemetry.get("crawl_errors") or ()),
                    "crawl_errors_count": int(crawl_telemetry.get("crawl_errors_count") or 0),
                    "source_health": str(crawl_telemetry.get("source_health") or "failed"),
                }
            )
            if not getattr(self.ledger, "read_only", False) and hasattr(self.ledger, "record_event"):
                try:
                    self.ledger.record_event(
                        "niche_researcher_crawl",
                        {
                            **crawl_record,
                            "ok": bool(result.get("ok")),
                            "opportunities_created": int(result.get("opportunities_created") or 0),
                            "model_used": result.get("model_used"),
                            "error": result.get("error"),
                        },
                        lane_id=job_id_str or None,
                    )
                except Exception:
                    pass
        recent = list(state.get("recent_jobs") or [])
        recent.insert(0, recent_entry)
        state["recent_jobs"] = recent[:20]
        self._save_state(cfg, state)
        return result

    def run_now(
        self,
        *,
        region_code: str | None = None,
        focus_topic: str = "",
        max_opportunities: int | None = None,
        model_tier: str | None = None,
    ) -> dict[str, Any]:
        """Queue an on-demand Deep Research job via M2M API and execute it immediately."""
        cfg = load_niche_researcher_config(self.config_path, env=self._env)
        client = self._client(cfg)
        created = client.create_job(
            region_code=region_code,
            focus_topic=focus_topic,
            max_opportunities=max_opportunities or cfg.max_opportunities,
            model_tier=model_tier or cfg.synthesis_model,
        )
        res = self.tick(force=True, dry_run=False)
        res["created_job_id"] = created.get("id")
        return res

    def status(self, *, check_remote: bool = False) -> dict[str, Any]:
        """Return configuration, next 06:00 schedule fire time, and recent job state."""
        cfg = load_niche_researcher_config(self.config_path, env=self._env)
        state = self._load_state(cfg)
        now_ts = float(self.now_fn())
        next_dt = next_fire_time(cfg.schedule_cron, cfg.schedule_tz, now_ts=now_ts)
        token_configured = bool(load_niche_api_token(env=self._env, env_path=self._env_path))
        last_crawl = state.get("last_crawl")
        if not isinstance(last_crawl, Mapping):
            last_crawl = _latest_crawl_event_from_ledger(self.ledger)
        else:
            last_crawl = dict(last_crawl)
        raw_source_health = state.get("source_health")
        source_health = dict(raw_source_health) if isinstance(raw_source_health, Mapping) else {}
        payload: dict[str, Any] = {
            "config_path": str(
                Path(self.config_path).expanduser()
                if self.config_path is not None
                else default_niche_researcher_config_path(self._env)
            ),
            "config": cfg.to_dict(),
            "worker_id": self._worker_id(cfg),
            "token_configured": token_configured,
            "wake_pending": self.has_pending_wake(cfg),
            "next_scheduled_run_utc": format_iso_utc(next_dt.timestamp()) if next_dt else None,
            "next_scheduled_run_local": format_local_datetime(next_dt) if next_dt else None,
            "last_scheduled_slot_key": state.get("last_scheduled_slot_key"),
            "last_run_at": state.get("last_run_at"),
            "last_job_id": state.get("last_job_id"),
            "last_ok": state.get("last_ok"),
            "last_crawl": last_crawl,
            "source_health": source_health,
            "recent_jobs": list(state.get("recent_jobs") or [])[:10],
            "promotions": _summarize_promotions_from_ledger(self.ledger, recent_limit=5),
        }
        if check_remote and token_configured:
            try:
                payload["remote_status"] = self._client(cfg).get_status()
            except Exception as exc:
                payload["remote_error"] = str(exc)
        return payload


def summarize_niche_researcher_state(
    ledger: FactoryLedger | None = None,
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Return a read-only, zero-network, token-safe Niche Researcher summary."""
    active_env = os.environ if env is None else env
    cfg = load_niche_researcher_config(config_path, env=active_env)
    state_path = Path(cfg.state_file).expanduser() if cfg.state_file else default_niche_researcher_state_path(active_env)
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, ValueError):
            state = {}
    now_ts = float(now) if now is not None else time.time()
    next_dt = next_fire_time(cfg.schedule_cron, cfg.schedule_tz, now_ts=now_ts)
    wake_path = Path(cfg.wake_file).expanduser() if cfg.wake_file else default_niche_research_wake_path(active_env)
    token_configured = bool(load_niche_api_token(env=active_env, env_path=env_path))
    last_crawl = state.get("last_crawl")
    if not isinstance(last_crawl, Mapping):
        last_crawl = _latest_crawl_event_from_ledger(ledger)
    else:
        last_crawl = dict(last_crawl)
    raw_source_health = state.get("source_health")
    source_health = dict(raw_source_health) if isinstance(raw_source_health, Mapping) else {}
    worker_id = cfg.worker_id or f"factory-niche-{socket.gethostname()}"
    cfg_dict = {
        k: v
        for k, v in cfg.to_dict().items()
        if "token" not in str(k).lower() or k == "token_configured"
    }
    return {
        "enabled": bool(cfg.enabled),
        "paused": bool(cfg.paused),
        "config": cfg_dict,
        "worker_id": worker_id,
        "token_configured": token_configured,
        "wake_pending": has_research_wake_marker(wake_path=wake_path, env=active_env),
        "next_scheduled_run_utc": format_iso_utc(next_dt.timestamp()) if next_dt else None,
        "next_scheduled_run_local": format_local_datetime(next_dt) if next_dt else None,
        "last_scheduled_slot_key": state.get("last_scheduled_slot_key"),
        "last_run_at": state.get("last_run_at"),
        "last_job_id": state.get("last_job_id"),
        "last_ok": state.get("last_ok"),
        "last_crawl": last_crawl,
        "source_health": source_health,
        "recent_jobs": list(state.get("recent_jobs") or [])[:10],
        "promotions": _summarize_promotions_from_ledger(ledger, recent_limit=5),
    }


def tick_niche_researcher(
    ledger: FactoryLedger,
    *,
    config_path: str | Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Convenience entry point used by `factory-ctl niche-research tick`."""
    watcher = NicheResearcher(ledger, config_path=config_path)
    return watcher.tick(force=force, dry_run=dry_run)
