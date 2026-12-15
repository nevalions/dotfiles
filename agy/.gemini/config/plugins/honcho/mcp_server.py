#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for the Honcho v3 REST API."""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "honcho", "version": "1.0.0"}

DEFAULT_BASE_URL = "http://100.64.0.16:18000"
DEFAULT_WORKSPACE_ID = "hermes-personal"
DEFAULT_PEER_ID = "linroot"
DEFAULT_AI_PEER_ID = "antigravity"

RESPONSE_LIMIT = 1024 * 1024
VALIDATION_LIMIT = 65536

ENV_FILES = (
    Path("~/.config/factory/.env"),
    Path("~/.honcho/.env"),
    Path("~/.codex/.env"),
)
HONCHO_CONFIG_PATH = Path("~/.honcho/config.json")
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
PLACEHOLDER_KEYS = {"", "<YOUR_API_KEY>", "YOUR_API_KEY"}
ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "honcho_profile",
        "description": "Read or update a peer's Honcho profile card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer": {"type": "string", "description": "Peer ID (defaults to HONCHO_PEER_ID)."},
                "target": {"type": "string", "description": "Optional target peer perspective."},
                "card": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "If provided, replaces the peer's profile card.",
                },
            },
        },
    },
    {
        "name": "honcho_context",
        "description": "Fetch peer context, representation, and relevant conclusions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer": {"type": "string", "description": "Peer ID (defaults to HONCHO_PEER_ID)."},
                "target": {"type": "string", "description": "Optional target peer."},
                "search_query": {"type": "string", "description": "Optional semantic search query."},
                "search_top_k": {"type": "integer", "description": "Max search results."},
                "search_max_distance": {"type": "number", "description": "Max semantic distance."},
                "include_most_frequent": {"type": "boolean", "description": "Include most frequent conclusions."},
                "max_conclusions": {"type": "integer", "description": "Max conclusions to return."},
            },
        },
    },
    {
        "name": "honcho_search",
        "description": "Search raw conversation messages for a peer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "peer": {"type": "string", "description": "Peer ID (defaults to HONCHO_PEER_ID)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "filters": {"type": "object", "description": "Optional search filters."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "honcho_reasoning",
        "description": "Run Honcho dialectic reasoning over a peer's memory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Question or reasoning prompt."},
                "peer": {"type": "string", "description": "Peer ID (defaults to HONCHO_PEER_ID)."},
                "target": {"type": "string", "description": "Optional target peer."},
                "reasoning_level": {
                    "type": "string",
                    "enum": ["minimal", "low", "medium", "high", "max"],
                    "default": "low",
                },
                "session_id": {"type": "string", "description": "Optional session scope."},
                "scope": {"type": ["string", "array"], "description": "Optional scope name(s)."},
                "include_evidence": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "honcho_conclude",
        "description": "Record, list, or delete Honcho conclusions for a peer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "peer": {"type": "string", "description": "Observed peer ID (defaults to HONCHO_PEER_ID)."},
                "observer": {"type": "string", "description": "Observer peer ID (defaults to HONCHO_AI_PEER_ID)."},
                "conclusion": {"type": "string", "description": "Conclusion text to record."},
                "session_id": {"type": "string", "description": "Optional session ID."},
                "list": {"type": "boolean", "description": "List conclusions when true."},
                "delete_id": {"type": "string", "description": "Conclusion ID to delete."},
                "page": {"type": "integer", "minimum": 1, "description": "Page number for list."},
                "size": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Page size for list."},
            },
        },
    },
]


def _is_valid_key(value: Any) -> bool:
    return isinstance(value, str) and value.strip() not in PLACEHOLDER_KEYS


def _expand_env_vars(value: str) -> str:
    return ENV_VAR_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value).strip()


def _parse_env_file(path: Path) -> dict[str, str]:
    expanded = path.expanduser()
    try:
        st = os.lstat(expanded)
    except OSError:
        return {}
    if not stat.S_ISREG(st.st_mode):
        return {}
    if (st.st_mode & 0o077) != 0:
        return {}
    try:
        text = expanded.read_text(encoding="utf-8")
    except OSError:
        return {}
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        parsed[key] = val
    return parsed


def _load_honcho_config(config_path: Path = HONCHO_CONFIG_PATH) -> dict[str, Any]:
    expanded = config_path.expanduser()
    try:
        st = os.lstat(expanded)
    except OSError:
        return {}
    if not stat.S_ISREG(st.st_mode):
        return {}
    if st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
        return {}
    try:
        data = json.loads(expanded.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _extract_config_api_key(cfg: dict[str, Any]) -> str | None:
    candidates: list[Any] = [cfg.get("apiKey")]
    auth = cfg.get("auth")
    if isinstance(auth, dict):
        candidates.append(auth.get("apiKey"))
    hosts = cfg.get("hosts")
    if isinstance(hosts, dict):
        for host_name in ("agy", "antigravity", "pi", "hermes"):
            host_cfg = hosts.get(host_name)
            if isinstance(host_cfg, dict):
                candidates.append(host_cfg.get("apiKey"))
        for host_cfg in hosts.values():
            if isinstance(host_cfg, dict):
                candidates.append(host_cfg.get("apiKey"))
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        resolved = _expand_env_vars(raw)
        if _is_valid_key(resolved):
            return resolved
    return None


def _rbw_api_key() -> str | None:
    if not shutil.which("rbw"):
        return None
    env = os.environ.copy()
    env.pop("RBW_TTY", None)
    try:
        unlocked = subprocess.run(
            ["rbw", "unlocked"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=3,
            check=False,
        )
        if unlocked.returncode != 0:
            return None
        res = subprocess.run(
            ["rbw", "get", "Honcho Codex"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val if _is_valid_key(val) else None


def resolve_settings(
    env_files: tuple[Path, ...] | None = None,
    config_path: Path | None = None,
) -> dict[str, str]:
    if env_files is None:
        env_files = ENV_FILES
    if config_path is None:
        config_path = HONCHO_CONFIG_PATH
    api_key = os.environ.get("HONCHO_API_KEY", "").strip()
    if not _is_valid_key(api_key):
        api_key = ""

    env_values: dict[str, str] = {}
    for env_file in env_files:
        parsed = _parse_env_file(env_file)
        for k, v in parsed.items():
            env_values.setdefault(k, v)
        if not api_key and _is_valid_key(parsed.get("HONCHO_API_KEY")):
            api_key = parsed["HONCHO_API_KEY"].strip()

    cfg = _load_honcho_config(config_path)
    if not api_key:
        api_key = _extract_config_api_key(cfg) or ""
    if not api_key:
        api_key = _rbw_api_key() or ""

    base_url = (
        os.environ.get("HONCHO_BASE_URL", "").strip()
        or env_values.get("HONCHO_BASE_URL", "").strip()
        or (cfg.get("baseUrl") if isinstance(cfg.get("baseUrl"), str) else "")
        or DEFAULT_BASE_URL
    ).rstrip("/")
    workspace_id = (
        os.environ.get("HONCHO_WORKSPACE_ID", "").strip()
        or env_values.get("HONCHO_WORKSPACE_ID", "").strip()
        or DEFAULT_WORKSPACE_ID
    )
    peer_id = (
        os.environ.get("HONCHO_PEER_ID", "").strip()
        or env_values.get("HONCHO_PEER_ID", "").strip()
        or DEFAULT_PEER_ID
    )
    ai_peer_id = (
        os.environ.get("HONCHO_AI_PEER_ID", "").strip()
        or env_values.get("HONCHO_AI_PEER_ID", "").strip()
        or DEFAULT_AI_PEER_ID
    )
    return {
        "api_key": api_key,
        "base_url": base_url,
        "workspace_id": workspace_id,
        "peer_id": peer_id,
        "ai_peer_id": ai_peer_id,
    }


def _should_bypass_proxy(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname
    if not host:
        return False
    lower = host.lower()
    if lower == "localhost" or lower.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(lower)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NETWORK


def _validate_base_url(base_url: str) -> None:
    """Reject any URL that would carry the bearer token off the allowlisted routes.

    Mirrors codex/.codex/honcho/rest.py: only HTTPS, loopback HTTP, or the
    fixed tailnet API route are permitted. Userinfo, query and fragment are
    rejected outright so a polluted HONCHO_BASE_URL cannot exfiltrate the key.
    """
    parsed = urllib.parse.urlsplit(base_url)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not (
            parsed.scheme == "https"
            or base_url == DEFAULT_BASE_URL
            or (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        raise RuntimeError(
            "Honcho requires HTTPS, loopback HTTP, or the existing tailnet API route."
        )


def _validation_detail(error: urllib.error.HTTPError) -> str:
    """Extract only safe, bounded validation-field messages from a 422 body."""
    try:
        raw = error.read(VALIDATION_LIMIT)
        if len(raw) >= VALIDATION_LIMIT:
            return ""
        details = json.loads(raw).get("detail")
        if not isinstance(details, list):
            return ""
        fields = {
            "body", "conclusions", "content", "observer_id", "observed_id",
            "session_id", "id", "metadata", "peers", "observe_me",
            "observe_others", "configuration",
        }
        types = {
            "value_error", "missing", "string_type", "string_too_long",
            "string_too_short", "list_type", "dict_type", "bool_type",
            "extra_forbidden", "string_pattern_mismatch", "too_long", "too_short",
        }
        messages = []
        for item in details[:3]:
            if not isinstance(item, dict):
                continue
            loc, kind = item.get("loc"), item.get("type")
            if (
                not isinstance(loc, list)
                or not 1 <= len(loc) <= 8
                or any(
                    not (isinstance(part, str) and part in fields or type(part) is int and 0 <= part <= 100)
                    for part in loc
                )
                or kind not in types
            ):
                continue
            message = "validation failed"
            match = re.fullmatch(
                r"(?:Value error, )?Content exceeds maximum embedding token limit of "
                r"([0-9]{1,9}) \(got ([0-9]{1,9}) tokens\)",
                str(item.get("msg", "")),
            )
            if kind == "value_error" and loc == ["body", "conclusions", 0] and match:
                message = f"embedding token limit {match[1]}, actual {match[2]} tokens"
            messages.append(f'{".".join(map(str, loc))} ({kind}): {message}')
        return "; ".join(messages)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return ""


class _HonchoHTTPError(RuntimeError):
    """HTTP error raised by _http_json carrying the sanitized status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _http_json(
    method: str,
    url: str,
    api_key: str,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(
                newurl, code, f"Honcho client refused redirect ({code})", headers, fp
            )

    handlers: list[Any] = []
    if _should_bypass_proxy(url):
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)

    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(RESPONSE_LIMIT + 1)
    except urllib.error.HTTPError as exc:
        detail = _validation_detail(exc) if exc.code == 422 else ""
        suffix = f" Validation: {detail}." if detail else ""
        raise _HonchoHTTPError(
            exc.code,
            f"Honcho request denied or failed (HTTP {exc.code}); "
            f"no credential or transport fallback was attempted.{suffix}",
        ) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Honcho connection error: {exc.reason}") from exc

    if len(raw_bytes) > RESPONSE_LIMIT:
        raise RuntimeError("Honcho response exceeded the 1 MiB read limit.")
    raw = raw_bytes.decode("utf-8")

    if not raw.strip():
        return {"ok": True}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}


def _build_url(base_url: str, path: str, query: dict[str, Any] | None = None) -> str:
    url = f"{base_url}{path}"
    if query:
        filtered = {
            k: ("true" if v is True else "false" if v is False else str(v))
            for k, v in query.items()
            if v is not None
        }
        if filtered:
            url = f"{url}?{urllib.parse.urlencode(filtered)}"
    return url


def _resolve_peer(
    peer_arg: Any,
    settings: dict[str, str],
    default_key: str = "peer_id",
) -> str:
    """Resolve explicit peer IDs and 'user'/'ai' aliases to configured Honcho peer IDs."""
    if not isinstance(peer_arg, str) or not peer_arg.strip():
        return settings[default_key]
    raw = peer_arg.strip()
    lowered = raw.lower()
    if lowered == "user":
        return settings["peer_id"]
    if lowered == "ai":
        return settings["ai_peer_id"]
    return raw


def _delete_enabled() -> bool:
    """Return True only when the operator explicitly opted into conclusion deletion."""
    return os.environ.get("HONCHO_ENABLE_DELETE", "").strip() == "1"


def _card_put_enabled() -> bool:
    """Return True only when the operator explicitly opted into profile card overwrites."""
    return os.environ.get("HONCHO_ENABLE_CARD_PUT", "").strip() == "1"


def _allowed_peers() -> frozenset[str] | None:
    """Return the configured peer allowlist, or None when no allowlist is set."""
    raw = os.environ.get("HONCHO_ALLOWED_PEERS", "").strip()
    if not raw:
        return None
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


def _assert_peer_allowed(peer_id: str) -> None:
    """Reject peer IDs outside the configured allowlist (no-op without one)."""
    allowed = _allowed_peers()
    if allowed is not None and peer_id not in allowed:
        raise RuntimeError(
            f"peer '{peer_id}' is not in the configured HONCHO_ALLOWED_PEERS allowlist"
        )


_PEER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _validate_peer_id(value: str, label: str = "peer") -> str:
    """Validate a peer identifier against traversal and Honcho ID syntax."""
    _quote_segment(value, label)
    cleaned = value.strip()
    if not _PEER_ID_RE.fullmatch(cleaned):
        raise ValueError(f"invalid {label}: {value!r}")
    return cleaned


def _auto_provision_peers_enabled() -> bool:
    """Return True unless HONCHO_AUTO_PROVISION_PEERS explicitly disables 404 peer creation."""
    return os.environ.get("HONCHO_AUTO_PROVISION_PEERS", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _ensure_peer(base_url: str, ws: str, peer_id: str, api_key: str) -> None:
    """Idempotently materialize a peer in the workspace, treating HTTP 409 as already present."""
    cleaned = _validate_peer_id(peer_id, "peer")
    _assert_peer_allowed(cleaned)
    try:
        _http_json(
            "POST",
            _build_url(base_url, f"/v3/workspaces/{ws}/peers"),
            api_key,
            {"id": cleaned},
        )
    except _HonchoHTTPError as exc:
        if exc.status_code != 409:
            raise


def provision_peer(peer_id: str, card: list[str] | None = None) -> dict[str, Any]:
    """Materialize a peer in the configured Honcho workspace and optionally PUT its card."""
    settings = resolve_settings()
    api_key = settings["api_key"]
    if not api_key:
        raise RuntimeError(
            "HONCHO_API_KEY is not configured. Set HONCHO_API_KEY, create a 0600 "
            "~/.config/factory/.env or ~/.honcho/config.json, or unlock rbw."
        )

    base = settings["base_url"]
    _validate_base_url(base)
    ws = _quote_segment(settings["workspace_id"], "workspace_id")
    resolved_peer = _resolve_peer(peer_id, settings, default_key="peer_id")
    cleaned = _validate_peer_id(resolved_peer, "peer")
    _assert_peer_allowed(cleaned)
    quoted_peer = _quote_segment(cleaned, "peer")

    normalized_card: list[str] = []
    if card is not None:
        if not isinstance(card, list):
            raise ValueError("card must be a list of non-empty strings")
        for item in card:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("card items must be non-empty strings")
            normalized_card.append(item.strip())

    _ensure_peer(base, ws, cleaned, api_key)
    if card is not None:
        _http_json(
            "PUT",
            _build_url(base, f"/v3/workspaces/{ws}/peers/{quoted_peer}/card"),
            api_key,
            {"peer_card": normalized_card},
        )
    return {
        "ok": True,
        "workspace_id": settings["workspace_id"],
        "peer_id": cleaned,
        "card_updated": card is not None,
        "card_count": len(normalized_card) if card is not None else 0,
    }


def _quote_segment(value: str, label: str = "identifier") -> str:
    """Validate and URL-encode a single REST path segment, blocking traversal."""
    cleaned = value.strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"invalid {label}: {value!r}")
    return urllib.parse.quote(cleaned, safe="")


def handle_tool_call(name: str, arguments: dict[str, Any] | None) -> Any:
    """Dispatch an MCP tools/call invocation to the corresponding Honcho v3 REST endpoint."""
    args = arguments if isinstance(arguments, dict) else {}
    settings = resolve_settings()
    api_key = settings["api_key"]
    if not api_key:
        raise RuntimeError(
            "HONCHO_API_KEY is not configured. Set HONCHO_API_KEY, create a 0600 "
            "~/.config/factory/.env or ~/.honcho/config.json, or unlock rbw."
        )

    base = settings["base_url"]
    _validate_base_url(base)
    ws = _quote_segment(settings["workspace_id"], "workspace_id")
    observed_id = _resolve_peer(args.get("peer"), settings, default_key="peer_id")
    peer = _quote_segment(observed_id, "peer")
    target_arg = args.get("target")
    resolved_target = _resolve_peer(target_arg, settings) if isinstance(target_arg, str) and target_arg.strip() else None
    _assert_peer_allowed(observed_id)
    if resolved_target is not None:
        _quote_segment(resolved_target, "target")
        _assert_peer_allowed(resolved_target)

    if name == "honcho_profile":
        query = {"target": resolved_target}
        url = _build_url(base, f"/v3/workspaces/{ws}/peers/{peer}/card", query)
        if "card" in args and args["card"] is not None:
            if not _card_put_enabled():
                raise RuntimeError(
                    "honcho_profile card updates are disabled; set HONCHO_ENABLE_CARD_PUT=1 to enable"
                )
            card_body = {"peer_card": list(args["card"])}
            try:
                return _http_json("PUT", url, api_key, card_body)
            except _HonchoHTTPError as exc:
                if exc.status_code != 404 or not _auto_provision_peers_enabled():
                    raise
                for pid in dict.fromkeys(p for p in (observed_id, resolved_target) if p):
                    _ensure_peer(base, ws, pid, api_key)
                return _http_json("PUT", url, api_key, card_body)
        return _http_json("GET", url, api_key)

    if name == "honcho_context":
        query = {
            "target": resolved_target,
            "search_query": args.get("search_query"),
            "search_top_k": args.get("search_top_k"),
            "search_max_distance": args.get("search_max_distance"),
            "include_most_frequent": args.get("include_most_frequent"),
            "max_conclusions": args.get("max_conclusions"),
        }
        url = _build_url(base, f"/v3/workspaces/{ws}/peers/{peer}/context", query)
        return _http_json("GET", url, api_key)

    if name == "honcho_search":
        query_text = args.get("query")
        if not isinstance(query_text, str) or not query_text.strip():
            raise ValueError("honcho_search requires a non-empty 'query'")
        payload: dict[str, Any] = {
            "query": query_text,
            "limit": int(args.get("limit") or 10),
        }
        if isinstance(args.get("filters"), dict):
            payload["filters"] = args["filters"]
        url = _build_url(base, f"/v3/workspaces/{ws}/peers/{peer}/search")
        return _http_json("POST", url, api_key, payload)

    if name == "honcho_reasoning":
        query_text = args.get("query")
        if not isinstance(query_text, str) or not query_text.strip():
            raise ValueError("honcho_reasoning requires a non-empty 'query'")
        payload = {
            "query": query_text,
            "stream": False,
            "reasoning_level": str(args.get("reasoning_level") or "low"),
            "include_evidence": bool(args.get("include_evidence", False)),
        }
        if resolved_target is not None:
            payload["target"] = resolved_target
        for opt in ("session_id", "scope"):
            if args.get(opt) is not None:
                payload[opt] = args[opt]
        url = _build_url(base, f"/v3/workspaces/{ws}/peers/{peer}/chat")
        return _http_json("POST", url, api_key, payload)

    if name == "honcho_conclude":
        delete_id = args.get("delete_id")
        if isinstance(delete_id, str) and delete_id.strip():
            if not _delete_enabled():
                raise RuntimeError(
                    "honcho_conclude deletion is disabled; set HONCHO_ENABLE_DELETE=1 to enable"
                )
            cid = _quote_segment(delete_id, "delete_id")
            url = _build_url(base, f"/v3/workspaces/{ws}/conclusions/{cid}")
            return _http_json("DELETE", url, api_key)

        if args.get("list"):
            query = {"page": args.get("page"), "size": args.get("size")}
            url = _build_url(base, f"/v3/workspaces/{ws}/conclusions/list", query)
            return _http_json("POST", url, api_key, {"filters": {"observed_id": observed_id}})

        conclusion = args.get("conclusion")
        if not isinstance(conclusion, str) or not conclusion.strip():
            raise ValueError("honcho_conclude requires 'conclusion', 'list=true', or 'delete_id'")
        observer_id = _resolve_peer(args.get("observer"), settings, default_key="ai_peer_id")
        _quote_segment(observer_id, "observer")
        _assert_peer_allowed(observer_id)
        item: dict[str, Any] = {
            "content": conclusion.strip(),
            "observer_id": observer_id,
            "observed_id": observed_id,
        }
        if args.get("session_id") is not None:
            item["session_id"] = args["session_id"]
        url = _build_url(base, f"/v3/workspaces/{ws}/conclusions")
        payload_body = {"conclusions": [item]}
        try:
            return _http_json("POST", url, api_key, payload_body)
        except _HonchoHTTPError as exc:
            if exc.status_code != 404 or not _auto_provision_peers_enabled():
                raise
            for pid in dict.fromkeys((observer_id, observed_id)):
                _ensure_peer(base, ws, pid, api_key)
            return _http_json("POST", url, api_key, payload_body)

    raise ValueError(f"Unknown tool: {name}")


def _build_tools() -> list[dict[str, Any]]:
    """Return the tool list with destructive tools gated off by default.

    `delete_id` and card-`PUT` are opt-in via env; their schema properties are
    only advertised when the corresponding grant is enabled. The call-time
    guards in handle_tool_call remain as defense-in-depth.
    """
    tools = copy.deepcopy(TOOLS)
    for tool in tools:
        props = tool.get("inputSchema", {}).get("properties")
        if not isinstance(props, dict):
            continue
        if tool.get("name") == "honcho_conclude" and not _delete_enabled():
            props.pop("delete_id", None)
        elif tool.get("name") == "honcho_profile" and not _card_put_enabled():
            props.pop("card", None)
    return tools


def handle_rpc_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _build_tools()}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments")
        try:
            result = handle_tool_call(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            resp = handle_rpc_request(msg) if isinstance(msg, dict) else None
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
