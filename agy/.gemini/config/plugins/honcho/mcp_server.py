#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for the Honcho v3 REST API."""

from __future__ import annotations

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
    try:
        unlocked = subprocess.run(
            ["rbw", "unlocked"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if unlocked.returncode != 0:
            return None
        res = subprocess.run(
            ["rbw", "get", "Honcho Codex"],
            capture_output=True,
            text=True,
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
    if _should_bypass_proxy(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        open_fn = opener.open
    else:
        open_fn = urllib.request.urlopen

    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Honcho HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Honcho connection error: {exc.reason}") from exc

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


def _ensure_peer(base_url: str, ws: str, peer_id: str, api_key: str) -> None:
    """Ensure a peer exists in the workspace before creating conclusions."""
    url = _build_url(base_url, f"/v3/workspaces/{ws}/peers")
    _http_json("POST", url, api_key, {"id": peer_id})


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
    ws = urllib.parse.quote(settings["workspace_id"], safe="")
    observed_id = _resolve_peer(args.get("peer"), settings, default_key="peer_id")
    peer = urllib.parse.quote(observed_id, safe="")
    target_arg = args.get("target")
    resolved_target = _resolve_peer(target_arg, settings) if isinstance(target_arg, str) and target_arg.strip() else None

    if name == "honcho_profile":
        query = {"target": resolved_target}
        url = _build_url(base, f"/v3/workspaces/{ws}/peers/{peer}/card", query)
        if "card" in args and args["card"] is not None:
            return _http_json("PUT", url, api_key, {"peer_card": list(args["card"])})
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
            cid = urllib.parse.quote(delete_id.strip(), safe="")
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
        for peer_id in dict.fromkeys((observer_id, observed_id)):
            _ensure_peer(base, ws, peer_id, api_key)
        item: dict[str, Any] = {
            "content": conclusion.strip(),
            "observer_id": observer_id,
            "observed_id": observed_id,
        }
        if args.get("session_id") is not None:
            item["session_id"] = args["session_id"]
        url = _build_url(base, f"/v3/workspaces/{ws}/conclusions")
        return _http_json("POST", url, api_key, {"conclusions": [item]})

    raise ValueError(f"Unknown tool: {name}")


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
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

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
