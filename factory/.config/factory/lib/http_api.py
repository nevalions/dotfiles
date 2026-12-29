"""Lightweight stdlib HTTPS/mesh backend API for Agent Factory (headroom & promotions)."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .beads import file_bead, has_onboarded_beads
from .capabilities import read_available_ram_gb, read_free_disk_gb
from .jev_questions import DEFAULT_ENV_PATH, read_secure_env_key
from .ledger import FactoryLedger
from .niche_researcher import write_research_wake_marker
from .proactive import (
    TERMINAL_LANE_STATUSES,
    is_in_quiet_hours,
    load_proactive_config,
)

DEFAULT_API_PORT = 8780
MAX_PROMOTE_BODY_BYTES = 256 * 1024
ENV_HEADROOM_TOKEN = "NICHE_FINDER_FACTORY_HEADROOM_TOKEN"
ENV_PROMOTE_TOKEN = "NICHE_FINDER_FACTORY_TOKEN"
ENV_PROMOTE_REPO = "FACTORY_NICHE_PROMOTE_REPO"
ENV_API_HOST = "FACTORY_API_HOST"
ENV_API_PORT = "FACTORY_API_PORT"


def resolve_bind_host(host: str | None = None) -> str:
    """Resolve explicit bind IP or auto-detect Tailscale IPv4 with loopback fallback."""
    candidate = str(host or os.environ.get(ENV_API_HOST) or "auto").strip()
    if candidate and candidate.lower() != "auto":
        return candidate
    try:
        proc = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                raw = line.strip()
                if not raw:
                    continue
                try:
                    addr = ipaddress.ip_address(raw)
                except ValueError:
                    continue
                if addr.version == 4:
                    return str(addr)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "127.0.0.1"


def authenticate_bearer(
    auth_header: str | None,
    *,
    token_env_key: str,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
) -> tuple[bool, int, str]:
    """Fail-closed constant-time Bearer token authentication against 0600 .env."""
    if env is not None:
        expected = str(env.get(token_env_key) or "").strip()
    else:
        expected = read_secure_env_key(
            token_env_key,
            env_path=env_path or DEFAULT_ENV_PATH,
        ).strip()
    if not expected:
        return (False, int(HTTPStatus.SERVICE_UNAVAILABLE), f"{token_env_key} is not configured")

    raw_header = str(auth_header or "").strip()
    parts = raw_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return (False, int(HTTPStatus.UNAUTHORIZED), "Bearer token required")

    provided = parts[1].strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return (False, int(HTTPStatus.UNAUTHORIZED), "Invalid bearer token")

    return (True, int(HTTPStatus.OK), "ok")


def build_niche_headroom_payload(
    ledger: FactoryLedger,
    *,
    proactive_config_path: Path | None = None,
    worktrees_dir: Path | None = None,
    now: datetime | None = None,
    ram_gb_fn: Callable[[], float | None] | None = None,
    disk_gb_fn: Callable[[Path | None], float | None] | None = None,
) -> dict[str, Any]:
    """Build live Factory headroom JSON matching niche_finder.scheduler expectations."""
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cfg = load_proactive_config(proactive_config_path)
    lanes = ledger.list_lanes()
    active_lanes = sum(
        1
        for ln in lanes
        if ln.status not in TERMINAL_LANE_STATUSES and ln.status != "HELD"
    )
    max_auto_lanes = max(0, int(cfg.max_auto_lanes))
    available_slots = max(0, max_auto_lanes - active_lanes)
    in_quiet = is_in_quiet_hours(cfg.quiet_hours, now_hour=now_dt.hour)
    free_ram_gb = ram_gb_fn() if ram_gb_fn is not None else read_available_ram_gb()
    free_disk_gb = disk_gb_fn(worktrees_dir) if disk_gb_fn is not None else read_free_disk_gb(worktrees_dir)
    idle_night_slot = bool(
        cfg.enabled
        and not cfg.paused
        and not in_quiet
        and available_slots >= 1
    )
    return {
        "updated_at": now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "enabled": bool(cfg.enabled),
        "paused": bool(cfg.paused),
        "quiet_hours_active": in_quiet,
        "active_lanes": active_lanes,
        "max_auto_lanes": max_auto_lanes,
        "available_slots": available_slots,
        "free_ram_gb": free_ram_gb,
        "free_disk_gb": free_disk_gb,
        "min_free_ram_gb": float(cfg.min_free_ram_gb),
        "min_free_disk_gb": float(cfg.min_free_disk_gb),
        "idle_night_slot": idle_night_slot,
    }


def _resolve_promote_repo_path(
    requested_repo: str | None = None,
    *,
    default_repo_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
) -> Path:
    if default_repo_path is not None:
        base_default = Path(default_repo_path).expanduser().resolve()
    else:
        raw_env = (
            str(env.get(ENV_PROMOTE_REPO) or "").strip()
            if env is not None
            else read_secure_env_key(ENV_PROMOTE_REPO, env_path=env_path or DEFAULT_ENV_PATH).strip()
        )
        base_default = Path(raw_env or "~/code/niche-finder").expanduser().resolve()

    clean_req = str(requested_repo or "").strip()
    if clean_req and "/" not in clean_req and "\\" not in clean_req and ".." not in clean_req:
        candidate = (Path.home() / "code" / clean_req).resolve()
        if candidate.is_dir() and has_onboarded_beads(candidate):
            return candidate
    return base_default


def _format_niche_bead_description(payload: Mapping[str, Any], *, idempotency_key: str) -> str:
    cluster = payload.get("cluster") if isinstance(payload.get("cluster"), Mapping) else {}
    arbitrage = payload.get("arbitrage") if isinstance(payload.get("arbitrage"), Mapping) else {}
    feasibility = payload.get("feasibility") if isinstance(payload.get("feasibility"), Mapping) else {}
    evidence_urls = payload.get("evidence_urls") if isinstance(payload.get("evidence_urls"), list) else []
    targets = arbitrage.get("targets") if isinstance(arbitrage.get("targets"), list) else []

    lines = [
        "Promoted market-gap niche opportunity from `niche-finder`.",
        "",
        f"- **Cluster ID:** `{cluster.get('id', '')}` ({cluster.get('slug', '')})",
        f"- **Category:** `{cluster.get('category', '')}`",
        (
            f"- **Scores:** overall={cluster.get('overall_score', 0)}, "
            f"feasibility={feasibility.get('tier', '')} ({feasibility.get('total', 0)}), "
            f"arbitrage={arbitrage.get('score', 0)} (targets={', '.join(str(t) for t in targets) or 'none'}), "
            f"trend={cluster.get('trend_stage', '')} (velocity={cluster.get('velocity_score', 0)})"
        ),
        (
            f"- **Market signals:** US={cluster.get('us_count', 0)}, "
            f"ES={cluster.get('es_count', 0)}, RU={cluster.get('ru_count', 0)}"
        ),
        f"- **Requested by:** `{payload.get('requested_by') or 'unknown'}`",
        f"- **Idempotency-Key:** `{idempotency_key}`",
    ]
    rationale = str(arbitrage.get("rationale") or "").strip()
    if rationale:
        lines.append(f"- **Arbitrage rationale:** {rationale}")
    note = str(payload.get("note") or "").strip()
    if note:
        lines.append(f"- **Operator note:** {note}")
    clean_urls = [str(u).strip() for u in evidence_urls[:5] if str(u).strip()]
    if clean_urls:
        lines.append("")
        lines.append("## Evidence URLs")
        lines.extend(f"- {u}" for u in clean_urls)
    return "\n".join(lines)


def handle_niche_promote(
    ledger: FactoryLedger,
    payload: Mapping[str, Any],
    *,
    header_idempotency_key: str | None = None,
    promote_lock: threading.Lock | None = None,
    default_repo_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
    file_bead_fn: Callable[..., dict[str, Any]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Idempotently record and file a `manual-only` `niche-opportunity` Bead."""
    cluster = payload.get("cluster")
    if not isinstance(cluster, Mapping):
        return (int(HTTPStatus.BAD_REQUEST), {"detail": "Missing cluster object"})
    raw_title = " ".join(str(cluster.get("title") or "").split()).strip()
    if not raw_title:
        return (int(HTTPStatus.BAD_REQUEST), {"detail": "Missing cluster.title"})

    raw_cluster_id = cluster.get("id")
    cluster_id = int(raw_cluster_id) if isinstance(raw_cluster_id, int) and not isinstance(raw_cluster_id, bool) else None
    idem_key = str(header_idempotency_key or payload.get("idempotency_key") or "").strip()
    if not idem_key:
        if cluster_id is None:
            return (int(HTTPStatus.BAD_REQUEST), {"detail": "Missing Idempotency-Key"})
        idem_key = f"{cluster_id}:factory"

    lock = promote_lock or threading.Lock()
    with lock:
        existing = ledger.get_niche_promotion(idem_key)
        if existing is not None and str(existing.get("issue_id") or "").strip():
            issue_id = str(existing["issue_id"]).strip()
            return (
                int(HTTPStatus.OK),
                {
                    "ok": True,
                    "id": issue_id,
                    "issue_id": issue_id,
                    "repo": str(existing.get("repo") or ""),
                    "idempotent_replay": True,
                },
            )

        repo_path = _resolve_promote_repo_path(
            str(payload.get("repo") or ""),
            default_repo_path=default_repo_path,
            env=env,
            env_path=env_path,
        )
        bead_title = f"[niche] {raw_title}"[:180]
        description = _format_niche_bead_description(payload, idempotency_key=idem_key)
        create_fn = file_bead_fn or file_bead
        created = create_fn(
            repo_path,
            bead_title,
            description=description,
            priority=3,
            issue_type="feature",
            labels=("niche-opportunity", "manual-only"),
            push_dolt=True,
        )
        issue_id = str(created.get("issue_id") or "").strip()
        repo_name = str(created.get("repo") or repo_path.name).strip()
        ledger.record_niche_promotion(
            idempotency_key=idem_key,
            cluster_id=cluster_id,
            repo=repo_name,
            repo_path=str(repo_path),
            issue_id=issue_id,
            title=bead_title,
            requested_by=str(payload.get("requested_by") or "").strip(),
            note=str(payload.get("note") or "").strip(),
            payload=dict(payload),
        )
        return (
            int(HTTPStatus.CREATED),
            {
                "ok": True,
                "id": issue_id,
                "issue_id": issue_id,
                "repo": repo_name,
                "dolt_pushed": bool(created.get("dolt_pushed", False)),
                "idempotent_replay": False,
            },
        )


def make_factory_api_handler(
    *,
    ledger: FactoryLedger,
    proactive_config_path: Path | None = None,
    default_repo_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
    ram_gb_fn: Callable[[], float | None] | None = None,
    disk_gb_fn: Callable[[Path | None], float | None] | None = None,
    file_bead_fn: Callable[..., dict[str, Any]] | None = None,
    promote_lock: threading.Lock | None = None,
    wake_path: Path | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a thread-safe HTTP handler bound to the Factory ledger and config."""
    shared_lock = promote_lock or threading.Lock()

    class FactoryApiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, body: Mapping[str, Any], *, www_auth: bool = False) -> None:
            encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            if www_auth:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/healthz":
                self._send_json(int(HTTPStatus.OK), {"ok": True})
                return
            if path == "/api/niche/headroom":
                ok, code, detail = authenticate_bearer(
                    self.headers.get("Authorization"),
                    token_env_key=ENV_HEADROOM_TOKEN,
                    env=env,
                    env_path=env_path,
                )
                if not ok:
                    self._send_json(code, {"detail": detail}, www_auth=(code == int(HTTPStatus.UNAUTHORIZED)))
                    return
                try:
                    payload = build_niche_headroom_payload(
                        ledger,
                        proactive_config_path=proactive_config_path,
                        ram_gb_fn=ram_gb_fn,
                        disk_gb_fn=disk_gb_fn,
                    )
                except Exception as exc:
                    self._send_json(
                        int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        {"detail": f"headroom_failed:{type(exc).__name__}"},
                    )
                    return
                self._send_json(int(HTTPStatus.OK), payload)
                return
            self._send_json(int(HTTPStatus.NOT_FOUND), {"detail": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path not in ("/api/niche/promote", "/api/niche/research"):
                self._send_json(int(HTTPStatus.NOT_FOUND), {"detail": "Not found"})
                return
            ok, code, detail = authenticate_bearer(
                self.headers.get("Authorization"),
                token_env_key=ENV_PROMOTE_TOKEN,
                env=env,
                env_path=env_path,
            )
            if not ok:
                self._send_json(code, {"detail": detail}, www_auth=(code == int(HTTPStatus.UNAUTHORIZED)))
                return

            raw_len = self.headers.get("Content-Length")
            try:
                content_len = int(raw_len or "0")
            except ValueError:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"detail": "Invalid Content-Length"})
                return
            if content_len <= 0 or content_len > MAX_PROMOTE_BODY_BYTES:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"detail": "Invalid request body size"})
                return

            raw_bytes = self.rfile.read(content_len)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"detail": "Invalid JSON body"})
                return
            if not isinstance(parsed, dict):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"detail": "JSON body must be an object"})
                return

            if path == "/api/niche/research":
                try:
                    marker = write_research_wake_marker(parsed, wake_path=wake_path, env=env)
                except Exception as exc:
                    self._send_json(
                        int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        {"detail": f"research_wake_failed:{type(exc).__name__}"},
                    )
                    return
                self._send_json(
                    int(HTTPStatus.ACCEPTED),
                    {
                        "ok": True,
                        "queued_wake": True,
                        "job_id": str(parsed.get("job_id") or ""),
                        "region_code": str(parsed.get("region_code") or "").upper(),
                        "wake_file": str(marker),
                    },
                )
                return

            try:
                status_code, resp_body = handle_niche_promote(
                    ledger,
                    parsed,
                    header_idempotency_key=self.headers.get("Idempotency-Key"),
                    promote_lock=shared_lock,
                    default_repo_path=default_repo_path,
                    env=env,
                    env_path=env_path,
                    file_bead_fn=file_bead_fn,
                )
            except Exception as exc:
                self._send_json(
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                    {"detail": f"promote_failed:{type(exc).__name__}"},
                )
                return
            self._send_json(status_code, resp_body)

    return FactoryApiHandler


def create_factory_api_server(
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_API_PORT,
    ledger: FactoryLedger | None = None,
    db_path: Path | None = None,
    proactive_config_path: Path | None = None,
    default_repo_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    env_path: Path | None = None,
    ram_gb_fn: Callable[[], float | None] | None = None,
    disk_gb_fn: Callable[[Path | None], float | None] | None = None,
    file_bead_fn: Callable[..., dict[str, Any]] | None = None,
    wake_path: Path | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a configured `ThreadingHTTPServer` for Factory HTTP endpoints."""
    resolved_ledger = ledger or FactoryLedger(db_path=db_path)
    handler_cls = make_factory_api_handler(
        ledger=resolved_ledger,
        proactive_config_path=proactive_config_path,
        default_repo_path=default_repo_path,
        env=env,
        env_path=env_path,
        ram_gb_fn=ram_gb_fn,
        disk_gb_fn=disk_gb_fn,
        file_bead_fn=file_bead_fn,
        wake_path=wake_path,
    )
    server = ThreadingHTTPServer((host, int(port)), handler_cls)
    server.daemon_threads = True
    return server


def serve_factory_api(
    *,
    host: str | None = None,
    port: int | None = None,
    db_path: Path | None = None,
    proactive_config_path: Path | None = None,
    default_repo_path: Path | None = None,
    env_path: Path | None = None,
) -> int:
    """Run the Factory HTTP API server until interrupted."""
    bind_host = resolve_bind_host(host)
    raw_port = port if port is not None else int(os.environ.get(ENV_API_PORT) or DEFAULT_API_PORT)
    server = create_factory_api_server(
        host=bind_host,
        port=raw_port,
        db_path=db_path,
        proactive_config_path=proactive_config_path,
        default_repo_path=default_repo_path,
        env_path=env_path,
    )
    print(f"factory-api listening on http://{bind_host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
