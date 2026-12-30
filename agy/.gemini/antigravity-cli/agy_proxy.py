#!/usr/bin/env python3
"""Shared AGY SOCKS proxy and NO_PROXY resolver for non-zsh spawns (pi, factory, herdr)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from typing import Mapping

DEFAULT_MESH_PROXY_URL = "socks5h://100.64.0.16:1080"
DEFAULT_LOCAL_PROXY_URL = "socks5h://127.0.0.1:1080"
DEFAULT_NO_PROXY_ENTRIES: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "::1",
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    ".local",
)
PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_ZSHRC_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def read_zshrc_local_var(key: str, *, path: Path | None = None) -> str:
    """Safely parse a simple KEY=VALUE assignment from ~/.zshrc.local without executing shell."""
    target = (path or (Path.home() / ".zshrc.local")).expanduser()
    try:
        st = os.lstat(target)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return ""
    if st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
        return ""
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    resolved = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ZSHRC_ASSIGN_RE.match(line)
        if not match or match.group(1) != key:
            continue
        val = match.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif "#" in val:
            val = val.split("#", 1)[0].strip()
        resolved = val
    return resolved


def normalize_socks_proxy_url(raw: str) -> str:
    """Validate and upgrade socks5:// URLs to socks5h://."""
    proxy = str(raw or "").strip()
    if proxy.startswith("socks5://") and len(proxy) > len("socks5://"):
        return f"socks5h://{proxy[len('socks5://'):]}"
    if proxy.startswith("socks5h://") and len(proxy) > len("socks5h://"):
        return proxy
    raise ValueError("AGY_PROXY_URL must be a socks5:// or socks5h:// URL")


def _parse_host_port(proxy_url: str, default_port: int = 1080) -> tuple[str, int] | None:
    if "://" not in proxy_url:
        return None
    endpoint = proxy_url.split("://", 1)[1].split("/", 1)[0].strip()
    if not endpoint:
        return None
    if endpoint.startswith("[") and "]" in endpoint:
        end_bracket = endpoint.index("]")
        host = endpoint[1:end_bracket]
        rest = endpoint[end_bracket + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, default_port
    if ":" in endpoint:
        host, port_str = endpoint.rsplit(":", 1)
        if host and port_str.isdigit():
            return host, int(port_str)
        return None
    return endpoint, default_port


def _systemctl_check(verb: str, unit: str, *, user: bool = False) -> bool:
    if not shutil.which("systemctl"):
        return False
    cmd = ["systemctl"]
    if user:
        cmd.append("--user")
    cmd.extend([verb, "--quiet", unit])
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _tcp_reachable(host: str, port: int, timeout_s: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def resolve_agy_proxy_url(
    env: Mapping[str, str] | None = None,
    *,
    zshrc_local_path: Path | None = None,
    probe_timeout_s: float = 0.5,
) -> str:
    """Resolve the AGY SOCKS5h proxy URL using the same conflict-free rules as zshrc."""
    active_env = os.environ if env is None else env
    explicit = str(active_env.get("AGY_PROXY_URL") or "").strip()
    if not explicit:
        explicit = read_zshrc_local_var("AGY_PROXY_URL", path=zshrc_local_path)
    if explicit:
        return normalize_socks_proxy_url(explicit)

    raw_host = str(active_env.get("HOST") or "").strip() or socket.gethostname()
    host = raw_host.split(".", 1)[0].strip().lower()

    if host == "bay-claw" or _systemctl_check("is-active", "xray.service"):
        return DEFAULT_LOCAL_PROXY_URL

    mesh_raw = str(active_env.get("AGY_MESH_PROXY_URL") or "").strip() or DEFAULT_MESH_PROXY_URL
    mesh_proxy = normalize_socks_proxy_url(mesh_raw)
    parsed = _parse_host_port(mesh_proxy)
    if parsed and _tcp_reachable(parsed[0], parsed[1], timeout_s=probe_timeout_s):
        return mesh_proxy

    if host in {"archlinux", "asus-nix"} or (
        _systemctl_check("is-enabled", "k8s-tunnel.service")
        or _systemctl_check("is-enabled", "k8s-tunnel.service", user=True)
        or _systemctl_check("is-active", "k8s-tunnel.service")
        or _systemctl_check("is-active", "k8s-tunnel.service", user=True)
    ):
        return mesh_proxy

    return DEFAULT_LOCAL_PROXY_URL


def merge_no_proxy(existing_upper: str = "", existing_lower: str = "") -> str:
    """Merge default loopback/RFC1918/tailnet bypasses with existing NO_PROXY values."""
    seen: set[str] = set()
    merged: list[str] = []
    raw_items: list[str] = list(DEFAULT_NO_PROXY_ENTRIES)
    for raw in (existing_upper, existing_lower):
        if raw:
            raw_items.extend(part.strip() for part in raw.split(","))
    for item in raw_items:
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return ",".join(merged)


def build_agy_proxy_env(
    base_env: Mapping[str, str] | None = None,
    *,
    force: bool = False,
    zshrc_local_path: Path | None = None,
    probe_timeout_s: float = 0.5,
) -> dict[str, str]:
    """Return a copy of base_env populated with AGY proxy and merged NO_PROXY variables."""
    out = dict(os.environ if base_env is None else base_env)
    bypass = merge_no_proxy(out.get("NO_PROXY", ""), out.get("no_proxy", ""))
    out["NO_PROXY"] = bypass
    out["no_proxy"] = bypass

    explicit_env_proxy = bool(str(out.get("AGY_PROXY_URL") or "").strip())
    has_existing_proxy = any(str(out.get(key) or "").strip() for key in PROXY_ENV_KEYS)
    if force or explicit_env_proxy or not has_existing_proxy:
        proxy = resolve_agy_proxy_url(
            out,
            zshrc_local_path=zshrc_local_path,
            probe_timeout_s=probe_timeout_s,
        )
        for key in PROXY_ENV_KEYS:
            out[key] = proxy
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve AGY proxy environment variables.")
    parser.add_argument("--json", action="store_true", help="Print resolved proxy environment JSON.")
    parser.add_argument("--force", action="store_true", help="Override pre-set HTTP_PROXY/HTTPS_PROXY.")
    args = parser.parse_args(argv)
    try:
        resolved = build_agy_proxy_env(force=args.force)
    except ValueError as exc:
        print(f"agy: {exc}", file=sys.stderr)
        return 2
    keys = (*PROXY_ENV_KEYS, "NO_PROXY", "no_proxy")
    payload = {key: resolved[key] for key in keys if resolved.get(key)}
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        for key in keys:
            print(f"{key}={payload[key]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
